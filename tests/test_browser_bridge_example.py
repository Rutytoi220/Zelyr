"""Unit tests for the standalone stdlib browser bridge example client ("Drawstring" v1)."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from zelyr.tools.browser_native_host import validate_browser_command

_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "examples" / "standalone_browser_client.py"


def _load_example_module():
    spec = importlib.util.spec_from_file_location("standalone_browser_client", _EXAMPLE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_request_passes_real_host_validator():
    mod = _load_example_module()
    req_open = mod.build_request("open_tab", url="http://127.0.0.1:8080/")
    assert req_open["v"] == 1
    assert req_open["id"].startswith("drawstring_")
    ok, reason = validate_browser_command(req_open)
    assert ok is True, reason

    req_snap = mod.build_request("get_page_snapshot")
    ok, reason = validate_browser_command(req_snap)
    assert ok is True, reason

    # Host policy must still block evaluate_script.
    req_eval = mod.build_request("evaluate_script", script="1+1")
    ok, reason = validate_browser_command(req_eval)
    assert ok is False
    assert "not permitted" in reason


def test_missing_socket_reports_clear_error(tmp_path):
    mod = _load_example_module()
    missing = tmp_path / "does_not_exist.sock"
    with pytest.raises(ConnectionError, match="zelyr browser status"):
        mod.send_command("ping", socket_path=missing, timeout=1.0)


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_roundtrip_against_mock_unix_socket(tmp_path):
    mod = _load_example_module()
    sock_path = tmp_path / "browser_native_host.sock"
    received: list[dict] = []

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(2)

    def _serve():
        for _ in range(2):
            conn, _ = srv.accept()
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                req = json.loads(data.decode("utf-8"))
                received.append(req)
                if req["action"] == "open_tab":
                    resp = {"id": req["id"], "success": True, "url": req["url"]}
                else:
                    resp = {
                        "id": req["id"],
                        "success": True,
                        "title": "Test Page",
                        "url": "http://127.0.0.1:9999/",
                        "snapshot": '- [1] [Input:text] "Work Email" id="email-field"',
                    }
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        opened = mod.send_command("open_tab", socket_path=sock_path, timeout=2.0, url="http://127.0.0.1:9999/")
        assert opened["success"] is True
        snap = mod.send_command("get_page_snapshot", socket_path=sock_path, timeout=2.0)
        assert snap["success"] is True
        assert 'id="email-field"' in snap["snapshot"]
    finally:
        t.join(timeout=2.0)
        srv.close()

    assert [r["action"] for r in received] == ["open_tab", "get_page_snapshot"]
    assert all(r["v"] == 1 for r in received)
    assert all(validate_browser_command(r)[0] for r in received)
