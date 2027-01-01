"""Tests for cross-platform Ollama detection, launch flags, and gateway routes."""

from __future__ import annotations

import http.client
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zelyr.core import ollama_runtime
from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server


def _http(host: str, port: int, method: str, path: str, token: str | None = None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    hdrs = {"Authorization": f"Bearer {token}"} if token else {}
    conn.request(method, path, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    return resp.status, json.loads(raw)


def test_get_ollama_status_states(monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing & stopped
    monkeypatch.setattr(ollama_runtime, "find_ollama_binary", lambda: None)
    monkeypatch.setattr(ollama_runtime, "_ping_ollama", lambda _u, timeout_s=1.0: False)
    st = ollama_runtime.get_ollama_status("http://127.0.0.1:11434")
    assert st["installed"] is False and st["running"] is False
    assert st["binary_path"] is None and st["install_hint"]

    # Installed & stopped
    monkeypatch.setattr(ollama_runtime, "find_ollama_binary", lambda: "/usr/bin/ollama")
    st2 = ollama_runtime.get_ollama_status("http://127.0.0.1:11434")
    assert st2["installed"] is True and st2["running"] is False
    assert st2["binary_path"] == "/usr/bin/ollama"

    # Running
    monkeypatch.setattr(ollama_runtime, "_ping_ollama", lambda _u, timeout_s=1.0: True)
    st3 = ollama_runtime.get_ollama_status("http://127.0.0.1:11434")
    assert st3["installed"] is True and st3["running"] is True


def test_spawn_ollama_linux_vs_windows_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    popen_calls: list[tuple[list[str], dict]] = []

    def _fake_popen(cmd, **kwargs):
        popen_calls.append((list(cmd), dict(kwargs)))
        return MagicMock()

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr(
        "subprocess.run",
        lambda *_a, **_kw: MagicMock(stdout="", returncode=1),
    )

    # Linux uses start_new_session=True
    monkeypatch.setattr(ollama_runtime, "_platform_key", lambda: "linux")
    assert ollama_runtime.spawn_ollama_service("/usr/bin/ollama") is True
    assert popen_calls[-1][0] == ["/usr/bin/ollama", "serve"]
    assert popen_calls[-1][1].get("start_new_session") is True

    # Windows uses creationflags without start_new_session
    monkeypatch.setattr(ollama_runtime, "_platform_key", lambda: "win32")
    assert ollama_runtime.spawn_ollama_service("C:\\Ollama\\ollama.exe") is True
    assert popen_calls[-1][0] == ["C:\\Ollama\\ollama.exe", "serve"]
    assert "start_new_session" not in popen_calls[-1][1]
    flags = popen_calls[-1][1].get("creationflags", 0)
    expected = (
        getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    assert flags == expected


def test_gateway_ollama_routes_auth_and_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "gw"
    store = GatewayConfigStore(config_dir=cfg_dir)
    token = store.setup(host="127.0.0.1", port=0)["bearer_token"]

    monkeypatch.setattr(
        ollama_runtime,
        "get_ollama_status",
        lambda _url=None: {
            "installed": True,
            "running": False,
            "binary_path": "/usr/bin/ollama",
            "base_url": "http://127.0.0.1:11434",
            "download_url": "https://ollama.com/download/linux",
            "install_hint": "curl -fsSL https://ollama.com/install.sh | sh",
        },
    )
    monkeypatch.setattr(ollama_runtime, "ensure_ollama_running", lambda _url, timeout_s=8.0: True)
    monkeypatch.setattr(
        ollama_runtime,
        "install_ollama",
        lambda: {"ok": True, "installed": True, "message": "Ollama is already installed."},
    )

    server = create_gateway_server("127.0.0.1", 0, config_dir=cfg_dir)
    host, port = server.server_address[:2]
    thr = threading.Thread(target=server.serve_forever, daemon=True)
    thr.start()
    try:
        assert _http(host, port, "GET", "/v1/ollama/status")[0] == 401
        assert _http(host, port, "POST", "/v1/ollama/start")[0] == 401
        assert _http(host, port, "POST", "/v1/ollama/install")[0] == 401

        st, body = _http(host, port, "GET", "/v1/ollama/status", token=token)
        assert st == 200 and body["ok"] is True and body["installed"] is True

        st, body = _http(host, port, "POST", "/v1/ollama/start", token=token)
        assert st == 200 and body["ok"] is True

        st, body = _http(host, port, "POST", "/v1/ollama/install", token=token)
        assert st == 200 and body["ok"] is True and body["installed"] is True
    finally:
        server.shutdown()
        server.server_close()
        thr.join(timeout=2)
