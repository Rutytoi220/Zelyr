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
