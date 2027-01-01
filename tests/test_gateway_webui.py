"""Tests for the mobile-friendly Gateway WebUI/PWA and safe /send file downloads."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server
from zelyr.engine.remote_files import RemoteFileStore
from zelyr.engine.remote_router import dispatch_remote_message, dispatch_remote_message_rich


def _http_raw(
    method: str,
    url: str,
    payload: dict | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlparse(url)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def _start_server(tmp_path: Path, allowed_roots: list[Path], max_bytes: int = 1024 * 1024):
    cfg_dir = tmp_path / "cfg"
    store = GatewayConfigStore(cfg_dir)
    cfg = store.setup(host="127.0.0.1", port=41146)
    token = cfg["bearer_token"]
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        allowed_file_roots=allowed_roots,
        max_file_bytes=max_bytes,
    )
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}", token, cfg_dir


def test_pwa_static_routes_headers_and_no_token_leak(tmp_path: Path) -> None:
    allowed = tmp_path / "docs"
    allowed.mkdir()
    server, thread, base, token, _ = _start_server(tmp_path, [allowed])
    try:
        expected_assets = {
            "/": "text/html",
            "/styles.css": "text/css",
            "/app.js": "application/javascript",
            "/manifest.webmanifest": "application/manifest+json",
            "/sw.js": "application/javascript",
            "/icon-192.png": "image/png",
            "/icon-512.png": "image/png",
        }
        for route, mime_prefix in expected_assets.items():
            status, headers, body = _http_raw("GET", f"{base}{route}")
            assert status == 200, f"{route} returned {status}"
            assert headers.get("content-type", "").startswith(mime_prefix), f"{route}: {headers.get('content-type')}"
            assert headers.get("x-content-type-options") == "nosniff"
            assert "default-src 'self'" in headers.get("content-security-policy", "")
            assert token.encode("utf-8") not in body, f"Token leaked in {route}"
            if route == "/sw.js":
                assert headers.get("cache-control") == "no-cache"
                text = body.decode("utf-8")
                assert "/v1/" in text
                assert "return;" in text
            if route in ("/icon-192.png", "/icon-512.png"):
                assert body.startswith(b"\x89PNG\r\n\x1a\n")
            if route == "/":
                html = body.decode("utf-8")
                assert "manifest.webmanifest" in html
                assert "<script>" not in html.lower()
                assert "<style>" not in html.lower()
            if route == "/app.js":
                js = body.decode("utf-8")
                assert "innerHTML" not in js
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_auth_gating_and_send_roundtrip_sha256(tmp_path: Path) -> None:
    allowed = tmp_path / "docs"
    allowed.mkdir()
    sample = allowed / "report.txt"
    payload_bytes = b"Zelyr mobile PWA download payload\nline-2\n"
    sample.write_bytes(payload_bytes)
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()

    server, thread, base, token, _ = _start_server(tmp_path, [allowed])
    try:
        # Unauthenticated /v1/* routes (except health) must fail closed
        assert _http_raw("GET", f"{base}/v1/status")[0] == 401
        assert _http_raw("POST", f"{base}/v1/chat", {"message": "/status"})[0] == 401
        assert _http_raw("GET", f"{base}/v1/files/not-a-real-token")[0] == 401

        # /send <allowed_file>
        status, _, body = _http_raw("POST", f"{base}/v1/chat", {"message": f"/send {sample}"}, token=token)
        assert status == 200
        data = json.loads(body.decode("utf-8"))
        assert data["ok"] is True
        assert len(data["attachments"]) == 1
        att = data["attachments"][0]
        assert att["filename"] == "report.txt"
        assert att["size_bytes"] == len(payload_bytes)
        assert att["download_url"] == f"/v1/files/{att['token']}"
        assert str(sample) not in json.dumps(att)

        # Downloading without bearer must fail 401
        assert _http_raw("GET", f"{base}{att['download_url']}")[0] == 401

        # Downloading with bearer returns exact bytes + attachment header + no-store
        dl_status, dl_headers, dl_body = _http_raw("GET", f"{base}{att['download_url']}", token=token)
        assert dl_status == 200
        assert hashlib.sha256(dl_body).hexdigest() == expected_sha
        assert "attachment" in dl_headers.get("content-disposition", "")
        assert dl_headers.get("cache-control") == "no-store"
        assert dl_headers.get("x-content-type-options") == "nosniff"

        # Invalid token returns 404
        assert _http_raw("GET", f"{base}/v1/files/does-not-exist", token=token)[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_expired_token_rejected_in_file_store(tmp_path: Path) -> None:
    allowed = tmp_path / "docs"
    allowed.mkdir()
    sample = allowed / "note.txt"
    sample.write_text("hello", encoding="utf-8")

    store = RemoteFileStore(ttl_seconds=-1.0)
    att, err = store.register(sample, allowed_roots=[allowed])
    assert err is None and att is not None
    resolved, res_err = store.resolve(att.token)
    assert resolved is None
    assert "expired" in (res_err or "").lower()


def test_send_blocks_secrets_traversal_symlinks_and_oversized(tmp_path: Path) -> None:
    allowed = tmp_path / "docs"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    secret_outside = outside / "outside.txt"
    secret_outside.write_text("nope", encoding="utf-8")
    escape_link = allowed / "escape.txt"
    os.symlink(secret_outside, escape_link)

    dot_env = allowed / ".env"
    dot_env.write_text("SECRET=1\n", encoding="utf-8")
    ssh_dir = allowed / ".ssh"
    ssh_dir.mkdir()
    id_key = ssh_dir / "id_ed25519"
    id_key.write_text("PRIVATE KEY", encoding="utf-8")
    gw_json = allowed / "gateway.json"
    gw_json.write_text("{}\n", encoding="utf-8")
    cfg_toml = allowed / "config.toml"
    cfg_toml.write_text("x = 1\n", encoding="utf-8")
    big_file = allowed / "big.bin"
    big_file.write_bytes(b"a" * 2048)

    blocked_cases = [
        "../outside/outside.txt",
        str(escape_link),
        str(dot_env),
        str(id_key),
        str(gw_json),
        str(cfg_toml),
        str(big_file),
    ]
    for target in blocked_cases:
        rich = dispatch_remote_message_rich(
            f"/send {target}",
            allowed_file_roots=[allowed],
            max_file_bytes=512,
        )
        assert rich.attachments == [], f"Should block {target}"
        assert "refused" in rich.text.lower(), f"Expected refusal for {target}, got {rich.text}"

    # Backward compatibility: dispatch_remote_message still returns str
    legacy = dispatch_remote_message(
        f"/send {dot_env}",
        allowed_file_roots=[allowed],
        max_file_bytes=512,
    )
    assert isinstance(legacy, str)
    assert "refused" in legacy.lower()


def test_cli_gateway_pair_and_status_report_config_path(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "isolated_cfg"
    env = os.environ.copy()
    env["ZELYR_CONFIG_DIR"] = str(cfg_dir)
    env["ZELYR_DISABLE_NOTIFY"] = "1"

    pair_proc = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "gateway", "pair", "--host", "127.0.0.1", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    pair_data = json.loads(pair_proc.stdout)
    expected_path = str(cfg_dir / "gateway.json")
    assert pair_data["path"] == expected_path
    assert pair_data["pwa_url"] == "http://127.0.0.1:41146/"
    assert pair_data["tailscale_serve_cmd"] == "tailscale serve --bg 41146"
    assert Path(expected_path).is_file()

    status_proc = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "gateway", "status"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert expected_path in status_proc.stdout


def test_ensure_tailscale_serve_all_branches(monkeypatch) -> None:
    """Test every ensure_tailscale_serve branch offline with an injected runner."""
    import shutil
    from types import SimpleNamespace
    from zelyr.engine.gateway import ensure_tailscale_serve

    def _cp(rc: int = 0, out: str = "", err: str = ""):
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    running_status = json.dumps({
        "BackendState": "Running",
        "Self": {"DNSName": "demo-host.tail1234.ts.net."},
    })

    # 1. Tailscale CLI missing
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    res = ensure_tailscale_serve(41146)
    assert res["status"] == "unavailable"
    assert res["public_url"] is None

    # 2. BackendState Stopped -> not_running
    res = ensure_tailscale_serve(
        41146,
        runner=lambda cmd, _t: _cp(0, json.dumps({"BackendState": "Stopped"})),
    )
    assert res["status"] == "not_running"

    # 3. Already mapped to http://127.0.0.1:41146 -> reused (no serve --bg call)
    calls_reused: list[list[str]] = []

    def runner_reused(cmd: list[str], _t: float):
        calls_reused.append(cmd)
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return _cp(0, json.dumps({
                "Web": {
                    "demo-host.tail1234.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:41146"}}
                    }
                }
            }))
        raise AssertionError(f"Unexpected call: {cmd}")

    res = ensure_tailscale_serve(41146, runner=runner_reused)
    assert res["status"] == "reused"
    assert res["public_url"] == "https://demo-host.tail1234.ts.net/"
    assert res["https_port"] == 443
    assert all("--bg" not in c for c in calls_reused)

    # 4. Clean setup -> configures 443
    calls_clean: list[list[str]] = []

    def runner_clean(cmd: list[str], _t: float):
        calls_clean.append(cmd)
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return _cp(0, "{}")
        return _cp(0, "")

    res = ensure_tailscale_serve(41146, runner=runner_clean)
    assert res["status"] == "configured"
    assert res["https_port"] == 443
    assert res["public_url"] == "https://demo-host.tail1234.ts.net/"
    assert res["disable_cmd"] == "tailscale serve --https=443 off"
    assert any("--https=443" in c and "--bg" in c for c in calls_clean)

    # 5. Port 443 occupied by another service -> falls back to 8443 without overwriting 443
    calls_fallback: list[list[str]] = []

    def runner_fallback(cmd: list[str], _t: float):
        calls_fallback.append(cmd)
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return _cp(0, json.dumps({
                "Web": {
                    "demo-host.tail1234.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:8080"}}
                    }
                }
            }))
        return _cp(0, "")

    res = ensure_tailscale_serve(41146, runner=runner_fallback)
    assert res["status"] == "configured"
    assert res["https_port"] == 8443
    assert res["public_url"] == "https://demo-host.tail1234.ts.net:8443/"
    assert all("--https=443" not in c for c in calls_fallback)

    # 6. Both 443 and 8443 occupied -> port_conflict
    def runner_conflict(cmd: list[str], _t: float):
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        return _cp(0, json.dumps({
            "Web": {
                "demo-host.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8080"}}},
                "demo-host.tail1234.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9090"}}},
            }
        }))

    res = ensure_tailscale_serve(41146, runner=runner_conflict)
    assert res["status"] == "port_conflict"
    assert res["public_url"] is None

    # 7. Access denied -> action_cmd = sudo tailscale set --operator=$USER
    def runner_denied(cmd: list[str], _t: float):
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return _cp(0, "{}")
        return _cp(1, "", "Access denied: serve config denied")

    res = ensure_tailscale_serve(41146, runner=runner_denied)
    assert res["status"] == "access_denied"
    assert res["action_cmd"] == "sudo tailscale set --operator=$USER"

    # 8. Consent URL -> needs_https_enable
    consent = "https://login.tailscale.com/f/serve?node=abc123"

    def runner_consent(cmd: list[str], _t: float):
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return _cp(0, running_status)
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return _cp(0, "{}")
        return _cp(1, f"Serve is not enabled on your tailnet. Visit {consent}", "")

    res = ensure_tailscale_serve(41146, runner=runner_consent)
    assert res["status"] == "needs_https_enable"
    assert res["action_cmd"] == consent


def test_bare_gateway_defaults_to_serve_and_respects_tty_token_policy(tmp_path: Path, monkeypatch) -> None:
    """Bare `zelyr gateway` defaults to serve, honors --no-tailscale, and only prints token on TTY."""
    from unittest.mock import MagicMock
    from zelyr.cli import main as cli_main
    from zelyr.engine import gateway as gw_mod

    cfg_dir = tmp_path / "gw_cfg"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    store = GatewayConfigStore(cfg_dir)
    token = store.setup(host="127.0.0.1", port=41146)["bearer_token"]

    ts_calls: list[int] = []

    def fake_ts(port: int, https_port=None):
        ts_calls.append(port)
        return {
            "status": "configured",
            "public_url": "https://box.tail.ts.net/",
            "https_port": https_port or 443,
            "message": "ok",
            "action_cmd": None,
            "disable_cmd": f"tailscale serve --https={https_port or 443} off",
        }

    fake_server = MagicMock()
    fake_server.bound_hosts = ["127.0.0.1"]
    fake_server.extra_bind_errors = []
    fake_server.serve_forever.side_effect = KeyboardInterrupt()
    monkeypatch.setattr(gw_mod, "create_gateway_server", lambda _h, _p, **_kw: fake_server)
    monkeypatch.setattr(gw_mod, "ensure_tailscale_serve", fake_ts)
    monkeypatch.setattr(gw_mod, "detect_tailscale_ipv4", lambda: None)

    def _run_cli(argv: list[str], *, isatty: bool) -> str:
        printed: list[str] = []
        monkeypatch.setattr(cli_main, "_print", lambda msg: printed.append(str(msg)))
        monkeypatch.setattr(sys.stdout, "isatty", lambda: isatty)
        args = cli_main._build_parser().parse_args(argv)
        cli_main.cmd_gateway(args)
        return "\n".join(printed)

    # Non-TTY `zelyr gateway --foreground` -> calls Tailscale helper, hides token
    out_nontty = _run_cli(["gateway", "--foreground"], isatty=False)
    assert ts_calls == [41146]
    assert "https://box.tail.ts.net/" in out_nontty
    assert token not in out_nontty
    assert "#token=" not in out_nontty

    # TTY `zelyr gateway --foreground` -> prints token & #token= link
    out_tty = _run_cli(["gateway", "--foreground"], isatty=True)
    assert token in out_tty
    assert f"https://box.tail.ts.net/#token={token}" in out_tty

    # --no-token suppresses token even on TTY
    out_notok = _run_cli(["gateway", "--foreground", "--no-token"], isatty=True)
    assert token not in out_notok

    # --no-tailscale skips ensure_tailscale_serve
    ts_calls.clear()
    out_nots = _run_cli(["gateway", "--foreground", "--no-tailscale"], isatty=False)
    assert ts_calls == []
    assert "Local URL:" in out_nots


def test_app_js_uses_hash_fragment_not_query_for_token() -> None:
    js = (Path(__file__).resolve().parent.parent / "zelyr" / "engine" / "gateway_pwa" / "app.js").read_text(encoding="utf-8")
    assert "window.location.hash" in js
    assert "history.replaceState" in js
    assert "window.location.search" in js
    # Ensure query string is only preserved when clearing hash, never parsed for token
    assert 'new URLSearchParams(window.location.search)' not in js


def test_detect_tailscale_ipv4_validation_and_fallback() -> None:
    import subprocess
    from zelyr.engine.gateway import detect_tailscale_ipv4

    # 1. Valid 100.64.0.0/10 IP from `tailscale status --json`
    def runner_status_ok(cmd, *_args, **_kw):
        assert cmd[:2] == ["tailscale", "status"]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"BackendState": "Running", "Self": {"TailscaleIPs": ["fd7a:115c::1", "100.100.33.1"]}}),
            stderr="",
        )

    assert detect_tailscale_ipv4(runner=runner_status_ok) == "100.100.33.1"

    # 2. Fallback to `tailscale ip -4` when status has no IPv4
    def runner_ip4_fallback(cmd, *_args, **_kw):
        if cmd[:2] == ["tailscale", "status"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"BackendState": "Running", "Self": {"TailscaleIPs": []}}),
                stderr="",
            )
        assert cmd[:2] == ["tailscale", "ip"]
        return subprocess.CompletedProcess(cmd, 0, stdout="100.64.0.42\n", stderr="")

    assert detect_tailscale_ipv4(runner=runner_ip4_fallback) == "100.64.0.42"

    # 3. Rejects non-CGNAT IPs (e.g. 192.168.1.10 or 127.0.0.1)
    def runner_non_cgnat(cmd, *_args, **_kw):
        if cmd[:2] == ["tailscale", "status"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"BackendState": "Running", "Self": {"TailscaleIPs": ["192.168.1.10", "127.0.0.1"]}}),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="192.168.1.10\n", stderr="")

    assert detect_tailscale_ipv4(runner=runner_non_cgnat) is None

    # 4. Missing binary returns None cleanly
    def runner_missing(_cmd, *_args, **_kw):
        raise FileNotFoundError("tailscale")

    assert detect_tailscale_ipv4(runner=runner_missing) is None


def test_gateway_server_extra_hosts_and_clean_shutdown(tmp_path: Path) -> None:
    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server

    cfg_dir = tmp_path / "gw_dual"
    GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)

    # Bind primary 127.0.0.1:0 plus an unbindable extra host to verify graceful error capture
    # and verify duplicate/wildcard extra hosts are ignored cleanly.
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        extra_hosts=["127.0.0.1", "0.0.0.0", "192.0.2.254"],
    )
    started = False
    thread = None
    try:
        assert "192.0.2.254" in server.extra_bind_errors
        assert "127.0.0.1" not in server.extra_bind_errors
        assert "0.0.0.0" not in server.extra_bind_errors

        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started = True
        status, _, body = _http_raw("GET", f"http://127.0.0.1:{port}/v1/health")
        assert status == 200
        assert json.loads(body.decode("utf-8"))["ok"] is True
    finally:
        if started:
            server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=2)


def test_cli_gateway_tailscale_ip_autobind_and_flags(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import MagicMock
    from zelyr.cli import main as cli_main
    from zelyr.engine import gateway as gw_mod

    cfg_dir = tmp_path / "gw_cli_ts"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]

    recorded_extra: list = []
    bind_errors_to_inject: dict[str, str] = {}

    def fake_create(host: str, port: int, **kwargs):
        recorded_extra.append((host, port, kwargs.get("extra_hosts")))
        srv = MagicMock()
        srv.extra_bind_errors = dict(bind_errors_to_inject)
        srv.serve_forever.side_effect = KeyboardInterrupt()
        return srv

    monkeypatch.setattr(gw_mod, "create_gateway_server", fake_create)
    monkeypatch.setattr(gw_mod, "detect_tailscale_ipv4", lambda: "100.100.33.1")
    monkeypatch.setattr(
        gw_mod,
        "ensure_tailscale_serve",
        lambda port, https_port=None: {
            "status": "configured",
            "public_url": "https://phone-box.ts.net/",
            "https_port": https_port or 443,
            "message": "ok",
            "action_cmd": None,
            "disable_cmd": "tailscale serve --https=443 off",
        },
    )

    def _run(argv: list[str], *, isatty: bool) -> str:
        out: list[str] = []
        monkeypatch.setattr(cli_main, "_print", lambda m: out.append(str(m)))
        monkeypatch.setattr(sys.stdout, "isatty", lambda: isatty)
        args = cli_main._build_parser().parse_args(argv)
        cli_main.cmd_gateway(args)
        return "\n".join(out)

    # 1. `zelyr gateway --foreground` on TTY auto-binds 100.100.33.1 and prints Phone (IP) + One-tap (IP)
    recorded_extra.clear()
    out_tty = _run(["gateway", "--foreground"], isatty=True)
    assert recorded_extra == [("127.0.0.1", 41146, ["100.100.33.1"])]
    assert "http://100.100.33.1:41146/" in out_tty
    assert "Phone (IP):" in out_tty
    assert f"http://100.100.33.1:41146/#token={token}" in out_tty
    assert "One-tap (IP):" in out_tty
    assert "https://phone-box.ts.net/" in out_tty
    assert f"https://phone-box.ts.net/#token={token}" in out_tty

    # 1b. When extra_bind_errors is populated, prints concise warning and omits Phone (IP)
    bind_errors_to_inject["100.100.33.1"] = "Cannot assign requested address"
    out_warn = _run(["gateway", "--foreground"], isatty=False)
    assert "Cannot assign requested address" in out_warn
    assert "Phone (IP):" not in out_warn
    bind_errors_to_inject.clear()

    # 2. Non-TTY omits Token and One-tap links
    out_nontty = _run(["gateway", "--foreground"], isatty=False)
    assert token not in out_nontty
    assert "#token=" not in out_nontty

    # 3. Explicit --host disables Tailscale IP auto-bind
    recorded_extra.clear()
    _run(["gateway", "--foreground", "--host", "127.0.0.1"], isatty=False)
    assert recorded_extra == [("127.0.0.1", 41146, None)]

    # 4. --no-tailscale disables Tailscale IP auto-bind
    recorded_extra.clear()
    _run(["gateway", "--foreground", "--no-tailscale"], isatty=False)
    assert recorded_extra == [("127.0.0.1", 41146, None)]


def test_pwa_static_csp_security_and_png_icons() -> None:
    import struct

    pwa_dir = Path(__file__).resolve().parent.parent / "zelyr" / "engine" / "gateway_pwa"
    html = (pwa_dir / "index.html").read_text(encoding="utf-8")
    css = (pwa_dir / "styles.css").read_text(encoding="utf-8")
    js = (pwa_dir / "app.js").read_text(encoding="utf-8")
    sw = (pwa_dir / "sw.js").read_text(encoding="utf-8")
    manifest = json.loads((pwa_dir / "manifest.webmanifest").read_text(encoding="utf-8"))

    # Strict CSP / zero external assets / zero XSS sinks / zero orb canvas
    assert "<script>" not in html
    assert "<canvas" not in html.lower()
    assert "pair-orb" not in html and "empty-orb" not in html
    assert "style=" not in html
    for content in (html, css, js):
        assert "http://" not in content
        assert "https://" not in content
    assert "innerHTML" not in js
    assert 'setAttribute("style"' not in js
    assert "cssText" not in js
    assert "requestAnimationFrame" not in js
    assert "isSecureContext" in js
    assert "execCommand" in js
    assert "/v1/" in sw
    assert "zelyr-pwa-v11" in sw
    assert "/send" not in html
    assert 'placeholder="Message Zelyr..."' in html
    assert manifest["background_color"] == "#0b0d12"
    assert manifest["theme_color"] == "#0b0d12"

    # PNG headers & exact dimensions for both icons
    for filename, expected_dim in (("icon-192.png", 192), ("icon-512.png", 512)):
        data = (pwa_dir / filename).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        assert data[12:16] == b"IHDR"
        w, h = struct.unpack("!II", data[16:24])
        assert (w, h) == (expected_dim, expected_dim)


def test_list_shareable_files_filters_secrets_traversal_and_symlinks(tmp_path: Path) -> None:
    from zelyr.engine.remote_files import list_shareable_files

    docs = tmp_path / "Documents"
    sub = docs / "projects"
    sub.mkdir(parents=True)
    (docs / "notes.txt").write_text("hello", encoding="utf-8")
    (sub / "report.pdf").write_bytes(b"%PDF-1.4")
    # Sensitive / hidden files that must never appear
    (docs / ".env").write_text("SECRET=1", encoding="utf-8")
    (docs / "gateway.json").write_text("{}", encoding="utf-8")
    (docs / "id_ed25519").write_text("key", encoding="utf-8")
    (docs / "cert.pem").write_text("pem", encoding="utf-8")
    ssh_dir = docs / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "id_rsa").write_text("rsa", encoding="utf-8")

    outside = tmp_path / "outside_secret.txt"
    outside.write_text("nope", encoding="utf-8")
    (docs / "escape_link.txt").symlink_to(outside)

    res = list_shareable_files([docs])
    assert res["ok"] is True
    assert res["roots"] == ["Documents"]
    names = {f["name"] for f in res["files"]}
    assert "notes.txt" in names
    assert {".env", "gateway.json", "id_ed25519", "cert.pem", "escape_link.txt"}.isdisjoint(names)
    dir_names = {d["name"] for d in res["dirs"]}
    assert "projects" in dir_names
    assert ".ssh" not in dir_names

    # Search finds nested report.pdf
    res_q = list_shareable_files([docs], query="report")
    assert res_q["ok"] is True
    assert [f["rel_path"] for f in res_q["files"]] == ["projects/report.pdf"]

    # Traversal rejected
    res_trav = list_shareable_files([docs], subpath="../outside")
    assert res_trav["ok"] is False


def test_gateway_files_list_and_share_endpoints(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    docs.mkdir()
    sample = docs / "budget.csv"
    payload = b"item,cost\ncoffee,5\n"
    sample.write_bytes(payload)
    expected_sha = hashlib.sha256(payload).hexdigest()
    (docs / ".env").write_text("TOP_SECRET=1", encoding="utf-8")

    server, thread, base, token, _ = _start_server(tmp_path, [docs])
    try:
        # Both endpoints require bearer auth
        assert _http_raw("GET", f"{base}/v1/files/list")[0] == 401
        assert _http_raw("POST", f"{base}/v1/files/share", {"root": "Documents", "path": "budget.csv"})[0] == 401

        st, _, list_body = _http_raw("GET", f"{base}/v1/files/list?root=Documents", token=token)
        assert st == 200
        listed = json.loads(list_body.decode("utf-8"))
        assert [f["name"] for f in listed["files"]] == ["budget.csv"]

        # Blocked secret share rejected
        st_blk, _, _ = _http_raw("POST", f"{base}/v1/files/share", {"root": "Documents", "path": ".env"}, token=token)
        assert st_blk == 403

        # Allowed share + download SHA-256 parity
        st_sh, _, sh_body = _http_raw("POST", f"{base}/v1/files/share", {"root": "Documents", "path": "budget.csv"}, token=token)
        assert st_sh == 200
        att = json.loads(sh_body.decode("utf-8"))["attachment"]
        st_dl, _, dl_bytes = _http_raw("GET", f"{base}{att['download_url']}", token=token)
        assert st_dl == 200
        assert hashlib.sha256(dl_bytes).hexdigest() == expected_sha
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_fuzzy_search_shareable_files_and_explicit_send_command(tmp_path: Path) -> None:
    from zelyr.engine.remote_files import search_shareable_files
    from zelyr.engine.remote_router import dispatch_remote_message

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"candbridge")
    (dl / "CANDBRIDGE-1.pdf").write_bytes(b"candbridge-1")
    (docs / "notes.pdf").write_bytes(b"notes")

    # Fuzzy search handles typo "CAMBDRIGE.pdf" -> CANDBRIDGE.pdf & CANDBRIDGE-1.pdf
    fuzzy = search_shareable_files("CAMBDRIGE.pdf", allowed_roots=[docs, dl], max_results=5)
    fuzzy_names = [p.name for p in fuzzy]
    assert "CANDBRIDGE.pdf" in fuzzy_names
    assert "CANDBRIDGE-1.pdf" in fuzzy_names

    # Explicit /send command continues to work as before
    s_legacy = dispatch_remote_message("/send notes.pdf", allowed_file_roots=[docs, dl])
    assert isinstance(s_legacy, str)
    assert "notes.pdf" in s_legacy


def test_usage_gateway_returns_structured_card_while_cli_render_unchanged(tmp_path: Path) -> None:
    from zelyr.engine.skills_and_memory import build_usage_report, render_usage_text

    # CLI/TUI render_usage_text() still emits box-drawing borders unchanged
    cli_report = build_usage_report({"turns": 2, "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}, "ollama", "qwen3:4b", None)
    cli_text = render_usage_text(cli_report)
    assert "╭─ Token Usage" in cli_text
    assert "╰" in cli_text

    docs = tmp_path / "Documents"
    docs.mkdir()
    server, thread, base, token, _ = _start_server(tmp_path, [docs])
    try:
        st, _, body = _http_raw("POST", f"{base}/v1/chat", {"message": "/usage"}, token=token)
        assert st == 200
        data = json.loads(body.decode("utf-8"))
        assert data["ok"] is True
        assert "╭" not in data["reply"]
        assert "╰" not in data["reply"]
        card = data["card"]
        assert card["kind"] == "usage"
        assert card["title"] == "Token Usage"
        assert len(card["metrics"]) == 4
        assert {m["label"] for m in card["metrics"]} == {"Prompt", "Completion", "Cached", "Total"}
        assert "note" in card
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_webui_think_scrubber_strips_closed_and_unclosed_tags(tmp_path: Path) -> None:
    from zelyr.engine.remote_router import dispatch_remote_message, dispatch_remote_message_rich, extract_think_blocks

    vis1, th1 = extract_think_blocks("<think>internal reasoning</think>Hello there!")
    assert vis1 == "Hello there!"
    assert th1 == "internal reasoning"

    vis2, th2 = extract_think_blocks("Partial answer<think>cut off mid-thought")
    assert vis2 == "Partial answer"
    assert th2 == "cut off mid-thought"

    # Backward-compatible str dispatch strips <think>
    s = dispatch_remote_message("hi", orchestrator_runner=lambda _p: "<think>plan</think>Hi!")
    assert s == "Hi!"

    rich = dispatch_remote_message_rich("hi", orchestrator_runner=lambda _p: "<think>plan</think>Hi!")
    assert rich.text == "Hi!"
    assert rich.thought == "plan"

    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server

    cfg_dir = tmp_path / "cfg_think"
    docs = tmp_path / "Documents"
    docs.mkdir()
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        allowed_file_roots=[docs],
        orchestrator_runner=lambda _p: "<think>checking</think>All good.",
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        st, _, body = _http_raw("POST", f"{base}/v1/chat", {"message": "hello"}, token=token)
        assert st == 200
        data = json.loads(body.decode("utf-8"))
        assert data["reply"] == "All good."
        assert data["thought"] == "checking"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_sessions_crud_and_think_scrub_history(tmp_path: Path) -> None:
    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server

    cfg_dir = tmp_path / "cfg_sess"
    docs = tmp_path / "Documents"
    docs.mkdir()
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        allowed_file_roots=[docs],
        orchestrator_runner=lambda p: f"<think>pondering {p}</think>Reply to {p}",
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def _req(method: str, path: str, body: dict | None = None, *, auth: bool = True):
        st, _, raw = _http_raw(method, f"{base}{path}", body, token=token if auth else None)
        return st, json.loads(raw.decode("utf-8"))

    try:
        # Unauthenticated session routes fail closed with 401
        assert _req("GET", "/v1/sessions", auth=False)[0] == 401
        assert _req("POST", "/v1/sessions", {"title": "Test"}, auth=False)[0] == 401

        # Create session
        st_c, body_c = _req("POST", "/v1/sessions", {"title": "Work Notes"})
        assert st_c == 200
        sid = body_c["session"]["id"]

        # Chat inside session persists user + assistant turns
        st_chat, body_chat = _req("POST", "/v1/chat", {"message": "hello", "session_id": sid})
        assert st_chat == 200
        assert body_chat["session_id"] == sid
        assert body_chat["reply"] == "Reply to hello"

        # List sessions returns Work Notes with 2 messages
        st_l, body_l = _req("GET", "/v1/sessions")
        assert st_l == 200
        assert any(s["id"] == sid and s["message_count"] == 2 for s in body_l["sessions"])

        # Get session scrubs <think> into thought
        st_g, body_g = _req("GET", f"/v1/sessions/{sid}")
        assert st_g == 200
        assert len(body_g["messages"]) == 2
        assert body_g["messages"][1]["content"] == "Reply to hello"
        assert body_g["messages"][1]["thought"] == "pondering hello"

        # PATCH rename
        st_p, body_p = _req("PATCH", f"/v1/sessions/{sid}", {"title": "Renamed Chat"})
        assert st_p == 200
        assert body_p["session"]["title"] == "Renamed Chat"

        # DELETE session
        st_d, body_d = _req("DELETE", f"/v1/sessions/{sid}")
        assert st_d == 200
        assert body_d["deleted"] == sid
        assert _req("GET", f"/v1/sessions/{sid}")[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_nl_messages_reach_orchestrator_and_send_file_tool_attaches(tmp_path: Path) -> None:
    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server
    from zelyr.engine.remote_files import run_find_shareable_files_tool, run_send_file_tool

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"%PDF-1.4 candbridge")
    (dl / "CANDBRIDGE-1.pdf").write_bytes(b"%PDF-1.4 candbridge-1")
    (docs / ".env").write_text("SECRET=1", encoding="utf-8")

    seen_prompts: list[str] = []

    def tool_using_runner(prompt: str):
        seen_prompts.append(prompt)
        found = run_find_shareable_files_tool("CAMBDRIGE.pdf")
        assert found["ok"] is True
        # Secret & traversal must be rejected by send_file tool
        assert run_send_file_tool(".env", root="Documents")["ok"] is False
        assert run_send_file_tool("../outside.txt", root="Documents")["ok"] is False
        # Valid send_file attaches the file directly to this turn's response
        sent = run_send_file_tool("CANDBRIDGE.pdf", root="Downloads")
        assert sent["ok"] is True
        return {
            "reply": "Found and attached CANDBRIDGE.pdf.",
            "tool_calls": [
                {"name": "find_shareable_files", "args": {"query": "CAMBDRIGE.pdf"}, "ok": True},
                {"name": "send_file", "args": {"path": "CANDBRIDGE.pdf", "root": "Downloads", "api_key": "secret123"}, "ok": True},
            ],
        }

    cfg_dir = tmp_path / "cfg_tools"
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        allowed_file_roots=[docs, dl],
        orchestrator_runner=tool_using_runner,
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        prompt = 'I have a file called "CAMBDRIGE.pdf" on my pc, can you send it to me pls?'
        st, _, raw = _http_raw("POST", f"{base}/v1/chat", {"message": prompt}, token=token)
        assert st == 200
        # Confirm NO regex intercepted the prompt before the orchestrator ran
        assert seen_prompts == [prompt]
        data = json.loads(raw.decode("utf-8"))
        assert data["reply"] == "Found and attached CANDBRIDGE.pdf."
        assert len(data["attachments"]) == 1
        assert data["attachments"][0]["filename"] == "CANDBRIDGE.pdf"
        # Confirm downloadable token works
        st_dl, _, dl_bytes = _http_raw("GET", f"{base}{data['attachments'][0]['download_url']}", token=token)
        assert st_dl == 200 and dl_bytes == b"%PDF-1.4 candbridge"
        # Confirm redacted tool_calls returned
        assert len(data["tool_calls"]) == 2
        assert "secret123" not in data["tool_calls"][1]["args"]
        assert "***" in data["tool_calls"][1]["args"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_gateway_model_list_and_switch(tmp_path: Path) -> None:
    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server

    docs = tmp_path / "Documents"
    docs.mkdir()
    switched: list[str] = []
    cfg_dir = tmp_path / "cfg_model"
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]
    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=cfg_dir,
        allowed_file_roots=[docs],
        model_lister=lambda: ["qwen3.5:4b", "llama3.2:1b"],
        model_switcher=lambda name: (switched.append(name) or True, f"Switched to {name}"),
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert _http_raw("GET", f"{base}/v1/models")[0] == 401
        st_m, _, raw_m = _http_raw("GET", f"{base}/v1/models", token=token)
        assert st_m == 200
        assert json.loads(raw_m.decode("utf-8"))["models"] == ["qwen3.5:4b", "llama3.2:1b"]

        st_l, _, raw_l = _http_raw("POST", f"{base}/v1/chat", {"message": "/model"}, token=token)
        assert st_l == 200
        data_l = json.loads(raw_l.decode("utf-8"))
        assert "Unknown command" not in data_l["reply"]
        assert data_l["card"]["kind"] == "models"
        assert {"qwen3.5:4b", "llama3.2:1b"}.issubset(set(data_l["card"]["models"]))
        assert data_l["card"]["active_model"] in data_l["card"]["models"]

        st_s, _, raw_s = _http_raw("POST", f"{base}/v1/chat", {"message": "/model llama3.2:1b"}, token=token)
        assert st_s == 200
        assert json.loads(raw_s.decode("utf-8"))["reply"] == "Switched to llama3.2:1b"
        assert switched == ["llama3.2:1b"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_raw_json_tool_leak_multistep_loop_and_arg_aliases(tmp_path: Path) -> None:
    import asyncio
    from zelyr.engine.remote_files import RemoteFileStore, bind_remote_file_context
    from zelyr.engine.remote_router import run_remote_turn_loop
    from zelyr.tools.remote_file_tools import FindShareableFilesTool, SendFileTool

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"%PDF-1.4 candbridge")
    (dl / "CANDBRIDGE-1.pdf").write_bytes(b"%PDF-1.4 candbridge-1")

    store = RemoteFileStore()

    # 1. Alias & wildcard handling on FindShareableFilesTool / SendFileTool
    with bind_remote_file_context(file_store=store, allowed_roots=[docs, dl]) as ctx:
        r_alias = asyncio.run(FindShareableFilesTool().execute(file_pattern="Cambridge*.pdf"))
        assert r_alias.success is True
        found_names = [f["name"] for f in r_alias.output["files"]]
        assert "CANDBRIDGE.pdf" in found_names

        r_fn = asyncio.run(FindShareableFilesTool().execute(filename="CAMBDRIGE.pdf"))
        assert r_fn.success is True
        assert "CANDBRIDGE.pdf" in [f["name"] for f in r_fn.output["files"]]

        r_send_alias = asyncio.run(SendFileTool().execute(file_name="CANDBRIDGE.pdf", root="Downloads"))
        assert r_send_alias.success is True
        assert len(ctx.attachments) == 1

    # 2. Multi-step loop: turn 1 emits raw JSON text -> turn 2 emits send_file -> turn 3 replies cleanly
    turn_idx = 0

    def fake_step(messages):
        nonlocal turn_idx
        turn_idx += 1
        if turn_idx == 1:
            return '{"name": "find_shareable_files", "arguments": {"file_pattern": "Cambridge*.pdf"}}'
        if turn_idx == 2:
            # Verify turn 1 tool output was fed back into message history
            assert any(m.get("role") == "tool" and "CANDBRIDGE.pdf" in m.get("content", "") for m in messages)
            return '{"name": "send_file", "arguments": {"filename": "CANDBRIDGE.pdf", "root": "Downloads"}}'
        return "Sent CANDBRIDGE.pdf."

    with bind_remote_file_context(file_store=store, allowed_roots=[docs, dl]) as ctx:
        reply_text, tool_calls = run_remote_turn_loop(
            [{"role": "user", "content": "Yo can you send my Cambridge pdf?"}],
            step_runner=fake_step,
            max_turns=6,
        )
        assert turn_idx == 3
        assert reply_text == "Sent CANDBRIDGE.pdf."
        assert '{"name":' not in reply_text
        assert [c["name"] for c in tool_calls] == ["find_shareable_files", "send_file"]
        assert len(ctx.attachments) == 1
        assert ctx.attachments[0].filename == "CANDBRIDGE.pdf"


def test_find_shareable_files_ranks_candbridge_with_exact_path_hint(tmp_path: Path) -> None:
    from zelyr.engine.remote_files import (
        RemoteFileStore,
        bind_remote_file_context,
        run_find_shareable_files_tool,
    )

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"%PDF-1.4 candbridge")
    (dl / "CANDBRIDGE-1.pdf").write_bytes(b"%PDF-1.4 candbridge-1")
    (docs / "unrelated_notes.txt").write_text("hello world", encoding="utf-8")

    with bind_remote_file_context(file_store=RemoteFileStore(), allowed_roots=[docs, dl]):
        res = run_find_shareable_files_tool("Cambridge statement of results")
    assert res["ok"] is True
    names = [f["name"] for f in res["files"]]
    assert names[:2] == ["CANDBRIDGE.pdf", "CANDBRIDGE-1.pdf"]
    assert res["files"][0]["path"] == "Downloads/CANDBRIDGE.pdf"
    assert res["files"][0]["rel_path"] == "CANDBRIDGE.pdf"
    assert res["files"][0]["root"] == "Downloads"
    assert "send_file" in res.get("hint", "")


def test_send_file_miss_returns_fuzzy_suggestions_without_auto_sending(tmp_path: Path) -> None:
    from zelyr.engine.remote_files import (
        RemoteFileStore,
        bind_remote_file_context,
        run_send_file_tool,
    )

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"%PDF-1.4 candbridge")
    (dl / "CANDBRIDGE-1.pdf").write_bytes(b"%PDF-1.4 candbridge-1")

    with bind_remote_file_context(file_store=RemoteFileStore(), allowed_roots=[docs, dl]) as ctx:
        res = run_send_file_tool("Cambridge statement of results.pdf")
        assert res["ok"] is False
        assert ctx.attachments == []
        suggestions = res.get("suggestions") or []
        assert suggestions
        assert suggestions[0]["path"] == "Downloads/CANDBRIDGE.pdf"
        assert "Downloads/CANDBRIDGE.pdf" in res.get("hint", "")

        # Combined `root/rel_path` format returned by find_shareable_files also works directly
        ok_res = run_send_file_tool("Downloads/CANDBRIDGE.pdf")
        assert ok_res["ok"] is True
        assert ok_res["attached"] is True
        assert len(ctx.attachments) == 1
        assert ctx.attachments[0].filename == "CANDBRIDGE.pdf"


def test_duplicate_failure_breaker_stops_remote_turn_loop_early(tmp_path: Path) -> None:
    from zelyr.engine.remote_files import RemoteFileStore, bind_remote_file_context
    from zelyr.engine.remote_router import run_remote_turn_loop

    docs = tmp_path / "Documents"
    dl = tmp_path / "Downloads"
    docs.mkdir()
    dl.mkdir()
    (dl / "CANDBRIDGE.pdf").write_bytes(b"%PDF-1.4 candbridge")

    step_count = 0

    def looping_step(_messages):
        nonlocal step_count
        step_count += 1
        return '{"name": "send_file", "arguments": {"filename": "Cambridge statement of results.pdf"}}'

    with bind_remote_file_context(file_store=RemoteFileStore(), allowed_roots=[docs, dl]) as ctx:
        reply_text, tool_calls = run_remote_turn_loop(
            [{"role": "user", "content": "send my Cambridge statement of results pdf"}],
            step_runner=looping_step,
            max_turns=8,
        )
        assert ctx.attachments == []
        assert step_count == 2
        assert len(tool_calls) == 2
        assert all(c["ok"] is False for c in tool_calls)
        assert any(c.get("summary") or c.get("error") for c in tool_calls)
        assert "Stopped retrying" in reply_text
        assert "Downloads/CANDBRIDGE.pdf" in reply_text


def test_pairing_three_number_flow_security_and_single_use_token(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    from unittest.mock import patch
    from zelyr.engine.gateway import PairingManager, create_gateway_server

    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    server = create_gateway_server(host="127.0.0.1", port=0, config_dir=tmp_path)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Request returns pair_id + 2-digit code only (no token, no decoys)
        status, _, body = _http_raw("POST", f"{base}/v1/pair/request", payload={"device_name": "Pixel 8"})
        assert status == 200
        req_data = json.loads(body.decode("utf-8"))
        pair_id = req_data["pair_id"]
        code = req_data["code"]
        assert len(code) == 2 and code.isdigit()
        assert "token" not in req_data
        assert "choices" not in req_data
        assert req_data["expires_in"] == 90

        # Pending poll returns pending
        s_pend, _, b_pend = _http_raw("GET", f"{base}/v1/pair/status?id={pair_id}")
        assert s_pend == 200
        assert json.loads(b_pend.decode("utf-8")) == {"status": "pending"}

        # Localhost pending endpoint lists choices without leaking target_code
        s_list, _, b_list = _http_raw("GET", f"{base}/v1/pair/pending")
        assert s_list == 200
        pending = json.loads(b_list.decode("utf-8"))["pending"]
        assert len(pending) == 1
        assert code in pending[0]["choices"]
        assert len(pending[0]["choices"]) == 3
        assert "target_code" not in pending[0]

        # 2. Wrong choice immediately denies and never yields a token
        wrong_choice = next(c for c in pending[0]["choices"] if c != code)
        s_wrong, _, b_wrong = _http_raw(
            "POST", f"{base}/v1/pair/respond", payload={"pair_id": pair_id, "choice": wrong_choice}
        )
        assert s_wrong == 200
        assert json.loads(b_wrong.decode("utf-8"))["status"] == "denied"
        s_after_wrong, _, b_after_wrong = _http_raw("GET", f"{base}/v1/pair/status?id={pair_id}")
        assert s_after_wrong == 200
        assert json.loads(b_after_wrong.decode("utf-8")) == {"status": "denied"}

        # 3. Correct choice approves; token returned ONCE and wiped immediately
        s2, _, b2 = _http_raw("POST", f"{base}/v1/pair/request", payload={"device_name": "Pixel 9"})
        assert s2 == 200
        req2 = json.loads(b2.decode("utf-8"))
        pid2, code2 = req2["pair_id"], req2["code"]
        s_ok, _, b_ok = _http_raw(
            "POST", f"{base}/v1/pair/respond", payload={"pair_id": pid2, "choice": code2}
        )
        assert s_ok == 200
        assert json.loads(b_ok.decode("utf-8"))["status"] == "approved"

        s_poll1, _, b_poll1 = _http_raw("GET", f"{base}/v1/pair/status?id={pid2}")
        assert s_poll1 == 200
        poll1 = json.loads(b_poll1.decode("utf-8"))
        assert poll1["status"] == "approved"
        assert poll1.get("token")

        s_poll2, _, b_poll2 = _http_raw("GET", f"{base}/v1/pair/status?id={pid2}")
        assert s_poll2 == 200
        poll2 = json.loads(b_poll2.decode("utf-8"))
        assert poll2 == {"status": "approved"}
        assert "token" not in poll2

        # 4. Expired request returns expired
        pm = PairingManager(ttl_seconds=10)
        ex = pm.create_request("OldPhone", ttl_seconds=10)
        pm._requests[ex["pair_id"]]["expires_at"] = 0.0
        assert pm.get_status(ex["pair_id"]) == {"status": "expired"}

        # 5. Non-localhost callers to /v1/pair/respond and /v1/pair/pending get 403
        with patch("zelyr.engine.gateway._is_localhost_client", return_value=False):
            s_forb_post, _, _ = _http_raw(
                "POST", f"{base}/v1/pair/respond", payload={"pair_id": pid2, "choice": code2}
            )
            s_forb_get, _, _ = _http_raw("GET", f"{base}/v1/pair/pending")
        assert s_forb_post == 403
        assert s_forb_get == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_parse_notify_action_handles_ids_labels_default_deny_and_empty() -> None:
    from zelyr.engine.gateway import _parse_notify_action

    choices = ["68", "92", "45"]
    # Action IDs
    assert _parse_notify_action("c0\n", choices) == ("68", None)
    assert _parse_notify_action("c1", choices) == ("92", None)
    assert _parse_notify_action("c2", choices) == ("45", None)
    # Direct numeric labels (some daemons return label instead of action key)
    assert _parse_notify_action("92\n", choices) == ("92", None)
    assert _parse_notify_action("45", choices) == ("45", None)
    # Deny, body click (default), empty / unknown
    assert _parse_notify_action("deny\n", choices) == (None, "deny")
    assert _parse_notify_action("default\n", choices) == (None, "default")
    assert _parse_notify_action("", choices) == (None, None)
    assert _parse_notify_action("99", choices) == (None, None)
