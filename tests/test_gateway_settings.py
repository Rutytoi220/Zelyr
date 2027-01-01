"""Tests for bearer-authenticated GET/POST /v1/settings and auto_syntax_check."""

from __future__ import annotations

import http.client
import json
import stat
import threading
from pathlib import Path

import pytest

from zelyr.core.syntax_check import check_file_syntax
from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server


def _req(host: str, port: int, method: str, path: str, body: dict | None = None, token: str | None = None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {}
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn.request(method, path, body=raw_body, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8")
    conn.close()
    return resp.status, json.loads(data)


def test_gateway_settings_auth_allowlist_and_permissions(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    # Seed an unrelated field and a secret field that must never leak or be clobbered.
    cfg_file = cfg_dir / "config.json"
    cfg_file.write_text(
        json.dumps({"openai_api_key": "sk-secret-do-not-leak", "custom_flag": 42}),
        encoding="utf-8",
    )

    store = GatewayConfigStore(config_dir=cfg_dir)
    token = store.setup(host="127.0.0.1", port=0)["bearer_token"]

    server = create_gateway_server("127.0.0.1", 0, config_dir=cfg_dir)
    host, port = server.server_address[:2]
    thr = threading.Thread(target=server.serve_forever, daemon=True)
    thr.start()
    try:
        # Unauthenticated calls fail closed with 401.
        st, _ = _req(host, port, "GET", "/v1/settings")
        assert st == 401
        st, _ = _req(host, port, "POST", "/v1/settings", {"safety_mode": "autopilot"})
        assert st == 401

        # GET returns defaults and never leaks secrets.
        st, body = _req(host, port, "GET", "/v1/settings", token=token)
        assert st == 200 and body["ok"] is True
        assert "sk-secret-do-not-leak" not in json.dumps(body)
        assert body["settings"] == {
            "safety_mode": "ask",
            "wayland_sandbox": "direct",
            "tool_schema_mode": "auto",
            "auto_syntax_check": True,
            "show_thinking": True,
        }
        assert isinstance(body["wayland_backends"], list)

        # Invalid enum rejected with 400.
        st, err = _req(host, port, "POST", "/v1/settings", {"safety_mode": "yolo"}, token=token)
        assert st == 400 and err["ok"] is False

        # Valid update persists, ignores unknown keys, keeps unrelated fields + 0600 mode.
        st, body = _req(
            host,
            port,
            "POST",
            "/v1/settings",
            {
                "safety_mode": "autopilot",
                "tool_schema_mode": "compact",
                "auto_syntax_check": False,
                "openai_api_key": "attacker-overwrite",
                "unknown_key": "ignored",
            },
            token=token,
        )
        assert st == 200 and body["ok"] is True
        assert body["settings"]["safety_mode"] == "autopilot"
        assert body["settings"]["tool_schema_mode"] == "compact"
        assert body["settings"]["auto_syntax_check"] is False
        assert "attacker-overwrite" not in json.dumps(body)

        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["openai_api_key"] == "sk-secret-do-not-leak"
        assert saved["custom_flag"] == 42
        assert "unknown_key" not in saved
        assert saved["auth_mode"] == "autopilot"
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    finally:
        server.shutdown()
        server.server_close()
        thr.join(timeout=2)


def test_auto_syntax_check_setting_toggles_checker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "zelyr_cfg"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    bad = tmp_path / "bad.json"
    bad.write_text("{broken", encoding="utf-8")

    # Default (unset) is enabled.
    assert check_file_syntax(bad) is not None

    # Explicitly disabled skips the check.
    (cfg_dir / "config.json").write_text(json.dumps({"auto_syntax_check": False}), encoding="utf-8")
    assert check_file_syntax(bad) is None


def test_runtime_stream_settings_follow_config_and_request_overrides(tmp_path: Path) -> None:
    from zelyr.engine.gateway import _resolve_runtime_stream_settings, _update_ui_settings

    cfg_dir = tmp_path / "rt_cfg"
    cfg_dir.mkdir(parents=True)

    # Defaults: auto schema (None = heuristic), show_thinking True, direct desktop.
    rt0 = _resolve_runtime_stream_settings(cfg_dir)
    assert rt0["compact_schemas"] is None
    assert rt0["show_thinking"] is True
    assert rt0["wayland_sandbox"] == "direct"

    # Compact + thinking off.
    _update_ui_settings(
        cfg_dir,
        {"tool_schema_mode": "compact", "show_thinking": False, "wayland_sandbox": "headless"},
    )
    rt1 = _resolve_runtime_stream_settings(cfg_dir)
    assert rt1["compact_schemas"] is True
    assert rt1["show_thinking"] is False
    assert rt1["wayland_sandbox"] == "headless"

    # Explicit request override wins over config default.
    rt_override = _resolve_runtime_stream_settings(cfg_dir, {"think": True})
    assert rt_override["show_thinking"] is True

    # Full schema forces compact_schemas=False.
    _update_ui_settings(cfg_dir, {"tool_schema_mode": "full"})
    rt2 = _resolve_runtime_stream_settings(cfg_dir)
    assert rt2["compact_schemas"] is False
