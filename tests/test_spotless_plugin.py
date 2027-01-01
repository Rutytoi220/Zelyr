"""Unit tests for the decoupled Spotless external plugin bridge (Path A)."""

from __future__ import annotations

import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from zelyr.tools.spotless_plugin import (
    SpotlessClient,
    auto_select_spotless_tier,
    build_spotless_mcp_command,
    check_vram_safety,
    format_latent_summary_if_enabled,
    is_dry_run_enforced,
)


def test_dry_run_enforced_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPOTLESS_DRY_RUN", raising=False)
    assert is_dry_run_enforced() is True
    assert is_dry_run_enforced(False) is True
    spec = build_spotless_mcp_command(dry_run=False)
    assert spec["env"]["SPOTLESS_DRY_RUN"] == "1"
    assert spec["env"]["SPOTLESS_PLUGINS"] == "arms"


def test_auto_select_spotless_tier_thresholds() -> None:
    assert auto_select_spotless_tier(4.0) == "at-spi2-tiny"
    assert auto_select_spotless_tier(8.0) == "4b-nf4"
    assert auto_select_spotless_tier(16.0) == "large"
    assert auto_select_spotless_tier(None) in ("at-spi2-tiny", "4b-nf4", "large")


def test_vram_safety_warning_on_8gb_envelope() -> None:
    safe = check_vram_safety(used_vram_gb=4.0, estimated_spotless_gb=2.0, limit_gb=7.2)
    assert safe["safe"] is True
    assert safe["warning"] is None

    unsafe = check_vram_safety(
        used_vram_gb=5.8,
        estimated_spotless_gb=2.0,
        limit_gb=7.2,
        active_local_model="gemma4:e4b",
    )
    assert unsafe["safe"] is False
    assert "gemma4:e4b" in str(unsafe["warning"])


def test_missing_socket_returns_graceful_error(tmp_path: Path) -> None:
    client = SpotlessClient(socket_path=tmp_path / "missing.sock")
    res = client.locate("Submit button")
    assert res["ok"] is False
    assert res["error_type"] == "SPOTLESS_DAEMON_DOWN"
    assert "spotless daemon" in res["error"]


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_mock_socket_capture_locate_and_dry_run_act(tmp_path: Path) -> None:
    sock_path = tmp_path / "spotless.sock"
    received: list[dict] = []

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(3)

    def _serve() -> None:
        for _ in range(3):
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(65536)
                req = json.loads(data.decode("utf-8"))
                received.append(req)
                cmd = req["cmd"]
                if cmd == "capture":
                    resp = {"ok": True, "path": "/tmp/patch.png", "w": 640, "h": 480}
                elif cmd == "locate":
                    resp = {"ok": True, "x": 120.0, "y": 240.0, "source": "at-spi2"}
                else:
                    resp = {"ok": True, "dry_run": req["args"]["dry_run"], "preview": "/tmp/act_preview.png"}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        client = SpotlessClient(socket_path=sock_path, timeout=2.0)
        cap = client.capture_frame(save_path="/tmp/patch.png")
        assert cap["ok"] is True

        loc = client.locate("Save")
        assert loc["ok"] is True
        assert loc["preferred_source"] == "at-spi2"

        act = client.act(120.0, 240.0, "click", dry_run=False)
        assert act["ok"] is True
        assert act["dry_run"] is True
        assert act["preview"] == "/tmp/act_preview.png"
    finally:
        t.join(timeout=2.0)
        srv.close()

    assert [r["cmd"] for r in received] == ["capture", "locate", "act"]


def test_latent_translator_hook_disabled_by_default() -> None:
    assert format_latent_summary_if_enabled({"summary": "ok"}, enable_translator=False) is None
    msg = format_latent_summary_if_enabled({"k": 4}, enable_translator=True)
    assert msg is not None and "600M" in msg


def test_builtin_spotless_mcp_preset() -> None:
    from zelyr.tools.mcp_client import list_mcp_presets, resolve_mcp_preset

    assert "spotless" in list_mcp_presets()
    resolved = resolve_mcp_preset("spotless")
    assert resolved["command"] == "spotless"
    assert resolved["args"] == ["serve-mcp"]
    assert resolved["env"]["SPOTLESS_DRY_RUN"] == "1"
    assert resolved["env"]["SPOTLESS_PLUGINS"] == "arms"
    assert resolved["env"]["SPOTLESS_TIER"] == "4b"


def test_activate_spotless_model_registers_and_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zelyr.tools.spotless_plugin import activate_spotless_model

    monkeypatch.delenv("SPOTLESS_DRY_RUN", raising=False)
    fake_dir = tmp_path / "spotless"
    fake_dir.mkdir()

    class _FakeCfg:
        def __init__(self) -> None:
            self.ollama_model = "gemma4:e4b"
            self.mcp_servers: dict = {}
            self.saved = False

        def save(self) -> None:
            self.saved = True

    cfg = _FakeCfg()
    res = activate_spotless_model(
        "spotless:4b",
        active_local_model="gemma4:e4b",
        spotless_dir=str(fake_dir),
        socket_path=tmp_path / "no.sock",
        used_vram_gb=5.0,
        config=cfg,
    )
    assert res["ok"] is True
    assert res["tier"] == "4b"
    assert res["env"]["SPOTLESS_DRY_RUN"] == "1"
    assert res["warning"] is not None and "gemma4:e4b" in res["warning"]
    assert cfg.ollama_model == "gemma4:e4b"  # chat LLM unchanged
    assert "spotless" in cfg.mcp_servers
    assert cfg.saved is True

    # Missing install returns clean message without crashing.
    missing = activate_spotless_model(
        "spotless:2b",
        spotless_dir=str(tmp_path / "missing_repo"),
        socket_path=tmp_path / "missing.sock",
    )
    if missing["ok"] is False:
        assert "Not installed" in missing["message"]


def test_model_modal_narrow_and_wide_widths_no_overflow() -> None:
    from zelyr.cli import tui

    orig_list = tui.filtered_model_list
    orig_idx = tui.model_index
    orig_eff = tui.effort_index
    try:
        tui.filtered_model_list = ["gemma4:e4b", "qwen3:8b", "spotless:4b", "spotless:2b", "spotless:atspi"]
        tui.model_index = 2
        tui.effort_index = 1
        for modal_w in (56, 96):
            inner_w = modal_w - 2
            ft = tui.render_model_modal_content(modal_width=modal_w)
            assert all(isinstance(x, tuple) and len(x) == 2 for x in ft)
            full_text = "".join(t for _, t in ft)
            for line in full_text.splitlines():
                assert len(line) <= inner_w, f"line overflow ({len(line)} > {inner_w}): {line!r}"
            assert "Esc" in full_text
            assert "Cancel" in full_text
    finally:
        tui.filtered_model_list = orig_list
        tui.model_index = orig_idx
        tui.effort_index = orig_eff


def test_mcp_interactive_modal_and_narrow_widths() -> None:
    from zelyr.cli import tui

    class _FakeCfg:
        mcp_servers = {"demo": {"command": "echo", "args": ["ok"]}}

    orig_items = tui.MCP_MENU_ITEMS
    orig_idx = tui.MCP_MENU_INDEX
    try:
        items = tui._build_mcp_menu_items(_FakeCfg())
        labels = [it["label"] for it in items]
        assert any("demo" in lbl for lbl in labels)
        assert any("spotless" in lbl for lbl in labels)
        assert any("Add custom server" in lbl for lbl in labels)

        tui.MCP_MENU_ITEMS = items
        tui.MCP_MENU_INDEX = 0
        for modal_w in (56, 96):
            inner_w = modal_w - 2
            ft = tui.render_mcp_modal_content(modal_width=modal_w)
            assert all(isinstance(x, tuple) and len(x) == 2 for x in ft)
            full_text = "".join(t for _, t in ft)
            for line in full_text.splitlines():
                assert len(line) <= inner_w, f"mcp modal overflow ({len(line)} > {inner_w}): {line!r}"
            assert "Esc" in full_text
    finally:
        tui.MCP_MENU_ITEMS = orig_items
        tui.MCP_MENU_INDEX = orig_idx


def test_active_spotless_badge_in_footer_and_model_modal() -> None:
    from zelyr.cli import tui

    orig_tier = tui.ACTIVE_SPOTLESS_TIER
    orig_list = tui.filtered_model_list
    try:
        tui.ACTIVE_SPOTLESS_TIER = "4b"
        badge = tui._resolve_active_spotless_badge()
        assert badge == "spotless:4b"
        assert tui._format_model_status("gemma4:e4b", badge) == "gemma4:e4b + spotless:4b"

        tui.filtered_model_list = ["gemma4:e4b", "spotless:4b", "spotless:2b"]
        ft = tui.render_model_modal_content(modal_width=96)
        full_text = "".join(t for _, t in ft)
        assert "● Active" in full_text
    finally:
        tui.ACTIVE_SPOTLESS_TIER = orig_tier
        tui.filtered_model_list = orig_list


def test_settings_modal_narrow_footer_no_clip_and_mcp_hjkl_hint() -> None:
    from zelyr.cli import tui

    for modal_w in (56, 96):
        inner_w = modal_w - 2
        ft = tui._render_settings_modal_content(visible_rows=8, modal_width=modal_w)
        assert all(isinstance(x, tuple) and len(x) == 2 for x in ft)
        full_text = "".join(t for _, t in ft)
        for line in full_text.splitlines():
            assert len(line) <= inner_w, f"settings overflow ({len(line)} > {inner_w}): {line!r}"
        assert "Esc Close" in full_text

    mcp_ft = tui.render_mcp_modal_content(modal_width=56)
    mcp_text = "".join(t for _, t in mcp_ft)
    assert "j/k" in mcp_text
    assert "Esc Close" in mcp_text
