"""Unit tests for unified browser + desktop observation and the STALE_OBSERVATION click guard."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from zelyr.perception import unified_observer as uo
from zelyr.tools import os_input


class FakeHypr:
    """In-memory stand-in for HyprlandIPCClient."""

    def __init__(self) -> None:
        self.active = {"address": "0xaaa", "class": "firefox", "title": "Docs", "workspace": {"name": "1"}}
        self.clients: List[Dict[str, Any]] = [
            dict(self.active),
            {"address": "0xbbb", "class": "kitty", "title": "Terminal", "workspace": {"name": "2"}},
        ]

    def can_connect(self) -> bool:
        return True

    async def get_active_window(self) -> Dict[str, Any]:
        return self.active

    async def get_clients(self) -> List[Dict[str, Any]]:
        return self.clients


class FakeBrowser:
    def __init__(self, url: str = "https://example.com/a") -> None:
        self.url = url

    async def __call__(self, want_dom: bool) -> Optional[Dict[str, Any]]:
        return {
            "url": self.url,
            "title": "Example",
            "dom_summary": "- [1] [Button] \"Submit\"\n- [2] [Link] \"Home\"" if want_dom else "",
            "element_count": 2,
            "backend": "fake",
        }


@pytest.fixture(autouse=True)
def _clean_state():
    uo.clear_latest_observation()
    yield
    uo.clear_latest_observation()


@pytest.mark.asyncio
async def test_unified_snapshot_combines_hyprland_and_browser_state() -> None:
    hypr, browser = FakeHypr(), FakeBrowser()
    obs = await uo.capture_unified_observation(
        hypr_client=hypr, browser_probe=browser, screenshot_path="/tmp/shot.png", now=1000.0
    )
    data = obs.to_dict()
    assert data["active_window"]["class"] == "firefox"
    assert data["window_count"] == 2 and len(data["windows"]) == 2
    assert data["browser"]["tab_url"] == "https://example.com/a"
    assert "Submit" in data["browser"]["dom_summary"]
    assert data["browser"]["dom_digest"] and data["screenshot_path"] == "/tmp/shot.png"
    assert obs.observation_id == f"obs_{obs.state_hash}"
    assert uo.get_latest_observation() is obs

    # Deterministic: identical inputs + timestamp give identical hash; URL change alters it
    again = await uo.capture_unified_observation(hypr_client=hypr, browser_probe=browser, now=1000.0, record=False)
    assert again.state_hash == obs.state_hash
    other = await uo.capture_unified_observation(
        hypr_client=hypr, browser_probe=FakeBrowser("https://example.com/b"), now=1000.0, record=False
    )
    assert other.state_hash != obs.state_hash


@pytest.mark.asyncio
async def test_guard_blocks_without_observation_and_on_window_or_url_change() -> None:
    hypr, browser = FakeHypr(), FakeBrowser()

    res = await uo.check_observation_fresh(hypr_client=hypr, browser_probe=browser)
    assert res is not None and res.success is False
    assert res.error_type == "STALE_OBSERVATION"
    assert "observe" in (res.remedy_hint or "")

    await uo.capture_unified_observation(hypr_client=hypr, browser_probe=browser)
    assert await uo.check_observation_fresh(hypr_client=hypr, browser_probe=browser) is None

    browser.url = "https://example.com/other"
    url_res = await uo.check_observation_fresh(hypr_client=hypr, browser_probe=browser)
    assert url_res is not None and url_res.error_type == "STALE_OBSERVATION"
    assert url_res.output["live_url"] == "https://example.com/other"

    browser.url = "https://example.com/a"
    hypr.active = {"address": "0xbbb", "class": "kitty", "title": "Terminal"}
    win_res = await uo.check_observation_fresh(hypr_client=hypr, browser_probe=browser)
    assert win_res is not None and win_res.error_type == "STALE_OBSERVATION"
    assert win_res.output["live_window"] == "0xbbb"


@pytest.mark.asyncio
async def test_guard_blocks_expired_observation() -> None:
    hypr, browser = FakeHypr(), FakeBrowser()
    await uo.capture_unified_observation(hypr_client=hypr, browser_probe=browser, now=1000.0)
    res = await uo.check_observation_fresh(hypr_client=hypr, browser_probe=browser, now=1000.0 + 500, max_age_s=30)
    assert res is not None and res.error_type == "STALE_OBSERVATION"
    assert "old" in res.output["reason"]


@pytest.mark.asyncio
async def test_hyprland_tool_observe_action_records_observation() -> None:
    from zelyr.tools.hyprland_ipc import ManageDesktopWindowTool

    tool = ManageDesktopWindowTool(client=FakeHypr())  # type: ignore[arg-type]
    with patch.object(uo, "_default_browser_probe", FakeBrowser()):
        res = await tool.execute({"action": "observe"})
    assert res.success is True
    assert res.output["browser"]["tab_url"] == "https://example.com/a"
    assert uo.get_latest_observation() is not None


def _fake_ctrl() -> MagicMock:
    ctrl = MagicMock()
    ctrl.mouse_click = MagicMock()
    return ctrl


def test_click_mouse_blocked_then_allowed_after_fresh_observation() -> None:
    ctrl = _fake_ctrl()
    hypr = FakeHypr()
    allow = (True, "", None)
    with patch.object(os_input, "_authorize_os_input", return_value=allow), \
         patch.object(os_input, "_get_ctrl", return_value=ctrl), \
         patch.object(os_input, "_is_linux", return_value=True), \
         patch("zelyr.engine.hyprland_ipc.HyprlandIPCClient", return_value=hypr), \
         patch.object(uo, "_default_browser_probe", FakeBrowser()):
        # No observation yet -> blocked with structured STALE_OBSERVATION
        blocked = json.loads(os_input.click_mouse("left"))
        assert blocked["error_type"] == "STALE_OBSERVATION"
        assert "observe" in blocked["remedy_hint"]
        ctrl.mouse_click.assert_not_called()

        # Record observation (sync path) -> click succeeds
        import asyncio

        asyncio.run(uo.capture_unified_observation(hypr_client=hypr, browser_probe=FakeBrowser()))
        ok = os_input.click_mouse("left")
        assert "Clicked left" in ok
        ctrl.mouse_click.assert_called_once_with("left")

        # Active window changes after observation -> blocked again, no extra click
        hypr.active = {"address": "0xbbb", "class": "kitty", "title": "Terminal"}
        stale = json.loads(os_input.click_mouse("left"))
        assert stale["error_type"] == "STALE_OBSERVATION"
        ctrl.mouse_click.assert_called_once()


@pytest.mark.asyncio
async def test_cross_interface_browser_desktop_file_turn_transitions_and_state_deltas(tmp_path) -> None:
    """NativeOrchestrator transitions cleanly across browser -> desktop -> file turns without permanent lockout."""
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.core.plugins import get_tool_schemas, load_plugins

    load_plugins()
    all_schemas = get_tool_schemas(0)
    prompt = (
        "Open http://127.0.0.1:8123/orders in Chromium, then focus desktop window 'Order Inspector' "
        "and click Approve, then save summary.json in the workspace."
    )

    observed_tool_sets: List[set[str]] = []
    executed_calls: List[tuple[str, str]] = []
    windows_by_turn = [
        {"class": "chromium", "title": "Orders — Chromium"},
        {"class": "python3", "title": "Order Inspector"},
        {"class": "python3", "title": "Order Inspector"},
        {"class": "kitty", "title": "Workspace Shell"},
    ]

    async def fake_executor(name: str, args: dict):
        executed_calls.append((name, str(args.get("action") or "")))
        return {"success": True, "status": "success", "output": {"ok": True}}

    turn = 0

    async def mock_stream(payload):
        nonlocal turn
        turn += 1
        names = {
            (t.get("function") or {}).get("name") or t.get("name")
            for t in (payload.get("tools") or [])
            if isinstance(t, dict)
        }
        observed_tool_sets.append(names)
        if turn == 1:
            call = ("c1", "interact_with_browser", '{"action": "get_page_snapshot"}')
        elif turn == 2:
            call = ("c2", "desktop_control", '{"action": "mouse_click", "x": 120, "y": 80}')
        elif turn == 3:
            call = ("c3", "manage_desktop_window", '{"action": "observe"}')
        elif turn == 4:
            out_file = str(tmp_path / "summary.json")
            call = ("c4", "manage_workspace_file", json.dumps({"action": "write", "path": out_file, "content": "{}"}))
        else:
            yield {"choices": [{"delta": {"content": "Completed browser -> desktop -> file workflow."}}]}
            return
        yield {
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": call[0],
                        "type": "function",
                        "function": {"name": call[1], "arguments": call[2]},
                    }]
                }
            }]
        }

    orch = NativeOrchestrator(stream_provider=mock_stream, tool_executor=fake_executor)

    async def fake_active_win():
        idx = min(len(observed_tool_sets), len(windows_by_turn) - 1)
        return windows_by_turn[idx]

    with patch.object(NativeOrchestrator, "get_active_window", side_effect=fake_active_win):
        async for _ in orch.generate_stream({"messages": [{"role": "user", "content": prompt}], "tools": list(all_schemas)}):
            pass

    assert len(observed_tool_sets) >= 5
    # Turn 1 (Browser active): browser + window + workspace file available, desktop_control/interact_with_ui purged
    assert {"interact_with_browser", "manage_desktop_window", "manage_workspace_file"} <= observed_tool_sets[0]
    assert "desktop_control" not in observed_tool_sets[0]
    assert "interact_with_ui" not in observed_tool_sets[0]
    # Turn 2 (Desktop GUI active): desktop_control restored alongside browser + file tools
    assert {"desktop_control", "capture_screen", "interact_with_browser", "manage_workspace_file"} <= observed_tool_sets[1]
    # Turn 4 (Workspace terminal): manage_workspace_file still available
    assert "manage_workspace_file" in observed_tool_sets[3]
    assert executed_calls == [
        ("interact_with_browser", "get_page_snapshot"),
        ("desktop_control", "mouse_click"),
        ("manage_desktop_window", "observe"),
        ("manage_workspace_file", "write"),
    ]

    # Also verify structured before -> after state_delta across observations
    hypr = FakeHypr()
    browser = FakeBrowser("http://127.0.0.1:8123/orders")
    await uo.capture_unified_observation(hypr_client=hypr, browser_probe=browser, now=100.0)
    hypr.active = {"address": "0xbbb", "class": "python3", "title": "Order Inspector", "workspace": {"name": "2"}}
    browser.url = "http://127.0.0.1:8123/orders?approved=1"
    await uo.capture_unified_observation(hypr_client=hypr, browser_probe=browser, now=102.0)
    delta = uo.get_latest_state_delta()
    assert delta is not None
    assert delta["changed"]["window_changed"] is True
    assert delta["changed"]["url_changed"] is True
    assert delta["before"]["tab_url"] == "http://127.0.0.1:8123/orders"
    assert delta["after"]["tab_url"] == "http://127.0.0.1:8123/orders?approved=1"


@pytest.mark.asyncio
async def test_outcome_verifier_window_active_and_browser_contains_checks() -> None:
    """OutcomeVerifier supports window_active, browser_url_contains, and browser_dom_contains."""
    from zelyr.engine.hyprland_ipc import HyprlandIPCClient
    from zelyr.engine.verifier import OutcomeVerifier

    hypr = FakeHypr()
    # Provide _match_client compatibility via real static helper on HyprlandIPCClient
    hypr._match_client = HyprlandIPCClient._match_client  # type: ignore[attr-defined]
    browser = FakeBrowser("http://127.0.0.1:8080/dashboard?tab=metrics")

    # Pass via live injected clients/probes
    r_win_ok = await OutcomeVerifier.verify_criterion_async(
        {"check": "window_active", "target": "active", "expected": "firefox"},
        hyprland_client=hypr,
    )
    assert r_win_ok.success is True and r_win_ok.result == "PASS"

    r_win_fail = await OutcomeVerifier.verify_criterion_async(
        {"check": "window_active", "target": "kitty"},
        hyprland_client=hypr,
    )
    assert r_win_fail.success is False and r_win_fail.result == "FAIL"

    r_url_ok = await OutcomeVerifier.verify_criterion_async(
        {"check": "browser_url_contains", "target": "active", "expected": "/dashboard"},
        browser_probe=browser,
    )
    assert r_url_ok.success is True and r_url_ok.result == "PASS"

    r_url_fail = await OutcomeVerifier.verify_criterion_async(
        {"check": "browser_url_contains", "expected": "/settings"},
        browser_probe=browser,
    )
    assert r_url_fail.success is False and r_url_fail.result == "FAIL"

    r_dom_ok = await OutcomeVerifier.verify_criterion_async(
        {"check": "browser_dom_contains", "target": "active", "expected": 'Button] "Submit"'},
        browser_probe=browser,
    )
    assert r_dom_ok.success is True and r_dom_ok.result == "PASS"

    r_dom_fail = await OutcomeVerifier.verify_criterion_async(
        {"check": "browser_dom_contains", "expected": "NonExistentBanner"},
        browser_probe=browser,
    )
    assert r_dom_fail.success is False and r_dom_fail.result == "FAIL"


def test_execution_policy_requires_confirmation_on_sensitive_ui_and_allows_benign_local(tmp_path) -> None:
    """Sensitive browser/desktop actions require confirmation even in balanced/basic modes while benign local ops pass."""
    from zelyr.engine.execution_policy import (
        ExecutionPolicyConfig,
        ExecutionPolicyEngine,
        PolicyDecisionOutcome,
    )

    for mode in ("balanced", "basic"):
        engine = ExecutionPolicyEngine(config=ExecutionPolicyConfig(policy_mode=mode))

        # Benign read/observe, local 127.0.0.1 navigation, and workspace file writes -> ALLOW
        benign_cases = [
            ("manage_desktop_window", {"action": "observe"}),
            ("interact_with_browser", {"action": "get_page_snapshot"}),
            ("interact_with_browser", {"action": "navigate_url", "url": "http://127.0.0.1:8080/health"}),
            ("search_code", {"query": "def main"}),
            ("manage_workspace_file", {"action": "write", "path": str(tmp_path / "out.json"), "content": "{}"}),
        ]
        for tool_id, args in benign_cases:
            dec = engine.evaluate(tool_id, args, workspace_root=tmp_path)
            assert dec.outcome == PolicyDecisionOutcome.ALLOW, (mode, tool_id, args, dec.reason)

        # Sensitive browser & desktop actions -> REQUIRE_CONFIRMATION
        sensitive_cases = [
            ("interact_with_browser", {"action": "fill_element", "element_id": 2, "text": "hunter2", "selector": "#password", "submit": True}),
            ("interact_with_browser", {"action": "click_element", "element_id": 5, "text": "Pay Now - Checkout $49"}),
            ("interact_with_browser", {"action": "click_element", "element_id": 8, "text": "Send Email to customer"}),
            ("interact_with_browser", {"action": "upload_file", "path": "/tmp/report.csv", "url": "https://external.example/upload"}),
            ("desktop_control", {"action": "mouse_click", "target": "Delete Account Permanently"}),
            ("interact_with_ui", {"instruction": "Click Sign In and submit credentials"}),
        ]
        for tool_id, args in sensitive_cases:
            dec = engine.evaluate(tool_id, args, workspace_root=tmp_path)
            assert dec.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION, (mode, tool_id, args, dec.reason)
            assert dec.confirmation_required is True



class _FakeCDP:
    """Minimal CDPBrowserClient stand-in emulating Runtime.evaluate semantics."""

    def __init__(self) -> None:
        from zelyr.engine.browser_cdp import CDPBrowserClient

        self.evaluate_user_script = CDPBrowserClient.evaluate_user_script.__get__(self)
        self.get_page_text = CDPBrowserClient.get_page_text.__get__(self)

    def is_connected(self) -> bool:
        return True

    async def connect_tab(self) -> None:
        return None

    async def get_page_snapshot(self) -> Dict[str, Any]:
        return {"status": "success", "title": "Dash", "url": "http://127.0.0.1:1/", "snapshot": "- [1] [Button] \"Go\"", "element_count": 1}

    async def evaluate_script(self, expression: str, timeout: float = 5.0) -> Any:
        if "innerText" in expression:
            return "Release tag rel-abc API endpoint /api/v3/abc/status Health HEALTHY-ABC"
        if expression.lstrip().startswith("(async () =>") or expression.endswith(")()"):
            return {"wrapped": True}
        if "return " in expression:
            raise RuntimeError("JavaScript evaluation exception: {'description': 'SyntaxError: Illegal return statement'}")
        if "BROKEN(" in expression:
            raise RuntimeError("JavaScript evaluation exception: {'description': 'SyntaxError: missing ) after argument list'}")
        return 42


@pytest.mark.asyncio
async def test_cdp_extract_page_content_returns_visible_text_and_script_errors_are_structured() -> None:
    """Live-run regression: extract_page_content exposes non-interactive page text; JS errors are SCRIPT_ERROR."""
    from zelyr.tools.browser_cdp import InteractWithBrowserTool

    tool = InteractWithBrowserTool(cdp_client=_FakeCDP())  # type: ignore[arg-type]

    content = await tool.execute({"action": "extract_page_content"})
    assert content.success is True
    assert "rel-abc" in content.output["page_text"] and "HEALTHY-ABC" in content.output["page_text"]

    returned = await tool.execute({"action": "evaluate_script", "expression": "const x = 1; return {x};"})
    assert returned.success is True and returned.output["result"] == {"wrapped": True}

    arrow = await tool.execute({"action": "evaluate_script", "expression": "async () => { return 1; }"})
    assert arrow.success is True and arrow.output["result"] == {"wrapped": True}

    bad = await tool.execute({"action": "evaluate_script", "expression": "BROKEN("})
    assert bad.success is False and bad.error_type == "SCRIPT_ERROR"
    assert "extract_page_content" in (bad.remedy_hint or "")
