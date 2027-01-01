"""Focused offline tests for Secure Browser Native Messaging & WebSocket Bridge.

Covers:
- Native Messaging manifest generation & multi-browser isolation
- Extension ID & origin validation
- Installation idempotency, atomic replacement & rollback on partial failure
- Restrictive permissions (0600/0700) & validation of invalid manifests
- Symlink attack rejection across manifest, launcher, socket, and token paths
- Ownership-verified uninstall preserving unrelated files
- WebSocket Origin allowlist & per-installation shared-secret auth (zero secret leakage)
- Message correlation, concurrent requests, replay/stale response rejection
- Disconnect, timeout, cancellation, and host restart recovery
- Transport priority (Native Messaging > authenticated WS), explicit CDP opt-in, no silent desktop fallback
- CLI `zelyr browser` commands (install-host, status, uninstall-host, tabs)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:
    from websockets import connect as ws_connect  # type: ignore[no-redef]

from zelyr.tools.browser_cdp import InteractWithBrowserTool
from zelyr.tools.browser_extension import (
    BrowserExtensionBridge,
    get_or_create_bridge_token,
)
from zelyr.tools.browser_native_host import (
    NATIVE_HOST_NAME,
    BrowserNativeHost,
    NativeBrowserClient,
    compute_unpacked_extension_id,
    default_browser_hosts_dir,
    get_live_browser_status,
    get_native_host_status,
    install_native_messaging_host,
    read_native_message,
    uninstall_native_messaging_host,
    validate_extension_origin,
    validate_native_host_manifest,
    write_native_message,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# 1. Manifest Generation, Multi-Browser Paths, Validation & Idempotency
# ---------------------------------------------------------------------------


class TestNativeMessagingInstallation:
    def test_manifest_generation_permissions_and_idempotency(self, tmp_path: Path):
        user_data = tmp_path / "chr_profile"
        wrapper = tmp_path / "zelyr_bin" / "zelyr-browser-host"
        ext_id = compute_unpacked_extension_id()

        res1 = install_native_messaging_host(
            user_data_dir=user_data,
            wrapper_path=wrapper,
            allowed_hosts=["127.0.0.1", "example.org"],
        )
        manifest_path = Path(res1["manifest_path"])
        launcher_path = Path(res1["launcher_path"])

        assert manifest_path.is_file()
        assert launcher_path.is_file()
        assert stat.S_IMODE(os.lstat(manifest_path).st_mode) == 0o600
        assert stat.S_IMODE(os.lstat(launcher_path).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(launcher_path.parent).st_mode) == 0o700

        mf = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert mf["name"] == NATIVE_HOST_NAME
        assert mf["type"] == "stdio"
        assert os.path.isabs(mf["path"])
        assert mf["path"] == str(launcher_path)
        assert mf["allowed_origins"] == [f"chrome-extension://{ext_id}/"]

        # Idempotent re-install preserves exact valid state
        res2 = install_native_messaging_host(
            user_data_dir=user_data,
            wrapper_path=wrapper,
            allowed_hosts=["127.0.0.1", "example.org"],
        )
        assert res2["manifest_path"] == res1["manifest_path"]
        assert validate_native_host_manifest(manifest_path)["state"] == "installed"

    def test_multi_browser_distinct_install_locations(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
        chr_dir = default_browser_hosts_dir("chromium")
        chrome_dir = default_browser_hosts_dir("chrome")
        brave_dir = default_browser_hosts_dir("brave")
        vivaldi_dir = default_browser_hosts_dir("vivaldi")
        edge_dir = default_browser_hosts_dir("edge")
        assert len({chr_dir, chrome_dir, brave_dir, vivaldi_dir, edge_dir}) == 5
        assert str(chr_dir).endswith("chromium/NativeMessagingHosts")
        assert str(chrome_dir).endswith("google-chrome/NativeMessagingHosts")
        assert str(brave_dir).endswith("BraveSoftware/Brave-Browser/NativeMessagingHosts")

        with pytest.raises(ValueError, match="Unsupported browser"):
            default_browser_hosts_dir("safari")

    def test_extension_id_and_origin_validation_fail_closed(self, tmp_path: Path):
        # Invalid extension IDs rejected before writing anything
        for bad_id in ("short", "z" * 32, "1" * 32, "../escape"):
            with pytest.raises(ValueError, match="Invalid Chromium extension ID"):
                install_native_messaging_host(
                    extension_id=bad_id,
                    user_data_dir=tmp_path / "p",
                    wrapper_path=tmp_path / "w",
                )
        assert not (tmp_path / "w").exists()

        # Origin validation
        valid_origin = "chrome-extension://" + ("a" * 32) + "/"
        ok, norm = validate_extension_origin(valid_origin, allowed_origins=[valid_origin])
        assert ok is True
        assert norm == valid_origin

        ok_bad, _ = validate_extension_origin("https://evil.example/", allowed_origins=[valid_origin])
        assert ok_bad is False
        ok_unlisted, _ = validate_extension_origin("chrome-extension://" + ("b" * 32) + "/", allowed_origins=[valid_origin])
        assert ok_unlisted is False
        ok_empty, _ = validate_extension_origin(valid_origin, allowed_origins=[])
        assert ok_empty is False

    def test_atomic_install_rollback_on_manifest_failure(self, tmp_path: Path):
        user_data = tmp_path / "prof"
        wrapper = tmp_path / "bin" / "zelyr-browser-host"
        orig_write = __import__("zelyr.tools.browser_native_host", fromlist=["_atomic_write_private_file"])._atomic_write_private_file

        call_count = 0

        def fail_on_manifest(target: Path, content: str, *, mode: int):
            nonlocal call_count
            call_count += 1
            if target.name.endswith(".json"):
                raise OSError("Simulated disk full on manifest write")
            return orig_write(target, content, mode=mode)

        with patch("zelyr.tools.browser_native_host._atomic_write_private_file", side_effect=fail_on_manifest):
            with pytest.raises(OSError, match="Simulated disk full"):
                install_native_messaging_host(user_data_dir=user_data, wrapper_path=wrapper)

        # Launcher created before failure MUST be rolled back!
        assert not wrapper.exists()
        assert not (user_data / "NativeMessagingHosts" / f"{NATIVE_HOST_NAME}.json").exists()

    def test_symlink_attacks_rejected_without_touching_targets(self, tmp_path: Path):
        victim = tmp_path / "victim.txt"
        victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")

        # 1. Symlink at manifest path
        hosts_dir = tmp_path / "hosts1"
        hosts_dir.mkdir()
        (hosts_dir / f"{NATIVE_HOST_NAME}.json").symlink_to(victim)
        with pytest.raises(PermissionError, match="symlink"):
            install_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=tmp_path / "bin1" / "host")
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

        # 2. Symlink at launcher path
        hosts_dir2 = tmp_path / "hosts2"
        bin_dir2 = tmp_path / "bin2"
        bin_dir2.mkdir()
        (bin_dir2 / "host").symlink_to(victim)
        with pytest.raises(PermissionError, match="symlink"):
            install_native_messaging_host(hosts_dir=hosts_dir2, wrapper_path=bin_dir2 / "host")
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

        # 3. Symlink at uninstall manifest path rejected
        with pytest.raises(PermissionError, match="symlink"):
            uninstall_native_messaging_host(hosts_dir=hosts_dir)
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

        # 4. Symlink at WS token path rejected
        tok_link = tmp_path / "ws.token"
        tok_link.symlink_to(victim)
        with pytest.raises(PermissionError, match="non-symlink"):
            get_or_create_bridge_token(token_path=tok_link)

    def test_uninstall_ownership_checks_and_preserves_unrelated_files(self, tmp_path: Path):
        hosts_dir = tmp_path / "hosts"
        hosts_dir.mkdir()
        unrelated = hosts_dir / "org.other.host.json"
        unrelated.write_text('{"name": "org.other.host"}\n', encoding="utf-8")
        wrapper = tmp_path / "bin" / "zelyr-browser-host"

        # Install and then cleanly uninstall
        install_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=wrapper)
        un_res = uninstall_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=wrapper)
        assert un_res["removed_manifest"] is True
        assert un_res["removed_launcher"] is True
        assert un_res["status"] == "uninstalled"
        assert unrelated.is_file()  # Unrelated user config preserved!

        # Idempotent uninstall when already absent
        un_again = uninstall_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=wrapper)
        assert un_again["status"] == "not_installed"

        # Refuse to delete foreign manifest at same filename
        foreign_manifest = hosts_dir / f"{NATIVE_HOST_NAME}.json"
        foreign_manifest.write_text('{"name": "com.other.vendor"}\n', encoding="utf-8")
        with pytest.raises(PermissionError, match="not owned"):
            uninstall_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=wrapper)
        assert foreign_manifest.is_file()

        # Refuse to delete foreign launcher
        foreign_manifest.unlink()
        foreign_launcher = tmp_path / "bin" / "foreign-script"
        foreign_launcher.write_text("#!/bin/sh\necho custom user script\n", encoding="utf-8")
        with pytest.raises(PermissionError, match="not owned by Zelyr"):
            uninstall_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=foreign_launcher)
        assert foreign_launcher.is_file()

    def test_status_distinguishes_missing_invalid_and_installed(self, tmp_path: Path):
        hosts_dir = tmp_path / "hosts"
        wrapper = tmp_path / "bin" / "zelyr-browser-host"
        sock = tmp_path / "missing.sock"

        # Missing
        st_missing = get_native_host_status(hosts_dir=hosts_dir, socket_path=sock)
        assert st_missing["install_state"] == "missing"
        assert st_missing["connection_state"] == "disconnected"

        # Invalid (corrupt JSON)
        hosts_dir.mkdir()
        mf = hosts_dir / f"{NATIVE_HOST_NAME}.json"
        mf.write_text("{broken json", encoding="utf-8")
        os.chmod(mf, 0o600)
        st_invalid = get_native_host_status(hosts_dir=hosts_dir, socket_path=sock)
        assert st_invalid["install_state"] == "invalid"
        assert st_invalid["validation_errors"]

        # Valid installed (but disconnected)
        mf.unlink()
        install_native_messaging_host(hosts_dir=hosts_dir, wrapper_path=wrapper)
        st_ok = get_native_host_status(hosts_dir=hosts_dir, socket_path=sock)
        assert st_ok["install_state"] == "installed"
        assert st_ok["manifest_valid"] is True
        assert st_ok["connection_state"] == "disconnected"

        # Invalid if launcher becomes non-executable or world-writable
        os.chmod(wrapper, 0o600)
        st_noexec = get_native_host_status(hosts_dir=hosts_dir, socket_path=sock)
        assert st_noexec["install_state"] == "invalid"
        assert any("not executable" in e for e in st_noexec["validation_errors"])


# ---------------------------------------------------------------------------
# 2. WebSocket Bridge Authentication, Origin Allowlist & Secret Safety
# ---------------------------------------------------------------------------


class TestSecureWebSocketBridge:
    @pytest.mark.asyncio
    async def test_rejects_unauthenticated_wrong_token_and_web_origins(self, tmp_path: Path, caplog):
        port = _free_port()
        tok_file = tmp_path / "ws.token"
        allowed_ext_origin = "chrome-extension://" + ("a" * 32) + "/"
        bridge = BrowserExtensionBridge(
            port=port,
            token_path=tok_file,
            require_auth=True,
            allowed_origins=[allowed_ext_origin],
            auth_timeout=0.5,
        )
        assert bridge.auth_token is not None and len(bridge.auth_token) >= 32
        assert stat.S_IMODE(os.lstat(tok_file).st_mode) == 0o600

        await bridge.start_server()
        try:
            caplog.set_level(logging.DEBUG, logger="zelyr.browser_bridge")
            uri = f"ws://127.0.0.1:{port}"

            # 1. Disallowed web Origin rejected even WITH valid token
            c_web = await ws_connect(
                uri,
                origin="https://evil.example",
                additional_headers={"Authorization": f"Bearer {bridge.auth_token}"},
            )
            await asyncio.sleep(0.08)
            assert bridge.is_connected() is False
            await c_web.wait_closed()
            assert c_web.close_code == 4403

            # 2. Wrong token rejected (4401)
            c_bad = await ws_connect(
                uri,
                origin=allowed_ext_origin.rstrip("/"),
                additional_headers={"Authorization": "Bearer wrong_secret_token_value"},
            )
            await asyncio.sleep(0.08)
            assert bridge.is_connected() is False
            await c_bad.wait_closed()
            assert c_bad.close_code == 4401

            # 3. Unauthenticated message rejected (4401)
            c_noauth = await ws_connect(uri, origin=allowed_ext_origin.rstrip("/"))
            await c_noauth.send(json.dumps({"id": "forged", "success": True}))
            await asyncio.sleep(0.08)
            assert bridge.is_connected() is False
            await c_noauth.wait_closed()
            assert c_noauth.close_code == 4401

            # 4. Initial auth message handshake with allowed extension origin succeeds
            c_ok = await ws_connect(uri, origin=allowed_ext_origin.rstrip("/"))
            await c_ok.send(json.dumps({"type": "auth", "token": bridge.auth_token}))
            ack = json.loads(await asyncio.wait_for(c_ok.recv(), timeout=1.0))
            assert ack["type"] == "auth_ok"
            assert ack["success"] is True
            assert bridge.is_connected() is True
            assert bridge.connected_origin == allowed_ext_origin.rstrip("/")

            # 5. Replayed response id cannot satisfy subsequent request
            async def replay_responder():
                req1 = json.loads(await c_ok.recv())
                await c_ok.send(json.dumps({"id": req1["id"], "success": True, "url": "https://first.example"}))
                # Replay req1 id right before answering req2
                req2 = json.loads(await c_ok.recv())
                await c_ok.send(json.dumps({"id": req1["id"], "success": True, "url": "https://replayed.example"}))
                await c_ok.send(json.dumps({"id": req2["id"], "success": True, "url": "https://second.example"}))

            t_resp = asyncio.create_task(replay_responder())
            r1 = await bridge.send_command("get_active_tab", timeout=2.0)
            r2 = await bridge.send_command("get_active_tab", timeout=2.0)
            await t_resp
            assert r1.get("url") == "https://first.example"
            assert r2.get("url") == "https://second.example"

            await c_ok.close()

            # Secret token MUST NEVER appear in logs
            assert bridge.auth_token not in caplog.text
        finally:
            await bridge.stop_server()


# ---------------------------------------------------------------------------
# 3. Native Host Concurrency, Replay, Disconnect, Timeout & Recovery
# ---------------------------------------------------------------------------


class TestNativeHostProtocolAndRecovery:
    @pytest.mark.asyncio
    async def test_concurrent_requests_replay_rejection_and_disconnect_recovery(self, tmp_path: Path):
        ext_id = "c" * 32
        origin = f"chrome-extension://{ext_id}/"
        sock_path = tmp_path / "host.sock"

        def _start_mock_host(responder_fn):
            r_in, w_in = os.pipe()
            r_out, w_out = os.pipe()
            stdin_bin = os.fdopen(r_in, "rb", buffering=0)
            to_host = os.fdopen(w_in, "wb", buffering=0)
            from_host = os.fdopen(r_out, "rb", buffering=0)
            stdout_bin = os.fdopen(w_out, "wb", buffering=0)
            host = BrowserNativeHost(
                origin=origin,
                allowed_origins=[origin],
                socket_path=sock_path,
                stdin_stream=stdin_bin,
                stdout_stream=stdout_bin,
            )
            t = threading.Thread(target=responder_fn, args=(from_host, to_host), daemon=True)
            t.start()
            task = asyncio.create_task(host.run())
            return host, task, to_host, from_host, t

        # Out-of-order concurrent responder
        def concurrent_responder(from_host, to_host):
            received: List[Dict[str, Any]] = []
            while True:
                try:
                    msg = read_native_message(from_host)
                except Exception:
                    break
                if msg is None:
                    break
                if msg.get("action") == "ping":
                    write_native_message(to_host, {
                        "id": msg["id"],
                        "action": "pong",
                        "success": True,
                        "extension_id": ext_id,
                        "extension_version": "1.5.1.0",
                    })
                elif msg.get("action") == "list_tabs":
                    write_native_message(to_host, {
                        "id": msg["id"],
                        "success": True,
                        "tabs": [{"id": 1, "url": "https://example.org", "title": "Example", "active": True}],
                    })
                elif msg.get("action") == "get_active_tab":
                    received.append(msg)
                    if len(received) == 2:
                        # Reply in REVERSE order to prove strict correlation!
                        write_native_message(to_host, {"id": received[1]["id"], "success": True, "url": "https://second.tab"})
                        write_native_message(to_host, {"id": received[0]["id"], "success": True, "url": "https://first.tab"})
                        received.clear()

        host, host_task, to_host, from_host, _t = _start_mock_host(concurrent_responder)
        try:
            for _ in range(40):
                if sock_path.exists():
                    break
                await asyncio.sleep(0.02)
            assert stat.S_IMODE(os.lstat(sock_path).st_mode) == 0o600

            client = NativeBrowserClient(socket_path=sock_path)

            # Live status probes ping + tabs cleanly
            live = await get_live_browser_status(socket_path=sock_path)
            assert live["connection_state"] == "connected"
            assert live["connected_transport"] == "native_messaging"
            assert live["connected_origin"] == origin
            assert live["connected_extension_id"] == ext_id
            assert live["tabs_count"] == 1

            # Two concurrent in-flight requests resolve accurately despite reverse reply order
            res_a, res_b = await asyncio.gather(
                client.send_command("get_active_tab", timeout=3.0),
                client.send_command("get_active_tab", timeout=3.0),
            )
            assert res_a.success and res_b.success
            assert {res_a.get("url"), res_b.get("url")} == {"https://first.tab", "https://second.tab"}

            # Duplicate/replayed cmd_id rejected directly by host
            dup = await host.handle_local_request({"id": res_a.get("id"), "action": "ping"})
            assert dup["success"] is False
            assert dup["error_type"] == "REPLAY_REJECTED"

            # Chromium exits (EOF on stdin) -> host shuts down cleanly & unlinks socket
            to_host.close()
            await asyncio.wait_for(host_task, timeout=2.0)
            assert not sock_path.exists()

            # Disconnected client returns structured error (never silent CDP/desktop fallback)
            disc = await client.send_command("list_tabs", timeout=1.0)
            assert disc.success is False
            assert disc.get("error_type") == "BROWSER_DISCONNECTED"
        finally:
            if not host_task.done():
                host_task.cancel()
            for f in (to_host, from_host):
                try:
                    f.close()
                except Exception:
                    pass

    @pytest.mark.asyncio
    async def test_native_host_preferred_over_ws_and_explicit_cdp_only(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("ZELYR_BROWSER_NATIVE_SOCKET", raising=False)
        tool = InteractWithBrowserTool()

        native_mock = AsyncMock(return_value=MagicMock(success=True, output={"success": True, "tabs": [{"id": 9}]}))
        ws_mock = AsyncMock()
        cdp_mock = AsyncMock()

        with patch("zelyr.tools.browser_native_host.NativeBrowserClient.is_socket_present", return_value=True), \
             patch("zelyr.tools.browser_native_host.NativeBrowserClient.is_available", AsyncMock(return_value=True)), \
             patch("zelyr.tools.browser_native_host.NativeBrowserClient.send_command", native_mock), \
             patch("zelyr.tools.browser_extension.BrowserExtensionBridge.is_connected", return_value=True), \
             patch("zelyr.tools.browser_extension.BrowserExtensionBridge.send_command", ws_mock), \
             patch("zelyr.tools.browser_cdp.CDPBrowserClient.is_available", cdp_mock):
            res = await tool.execute(action="list_tabs")
            assert res.success is True
            native_mock.assert_awaited_once()
            ws_mock.assert_not_awaited()
            cdp_mock.assert_not_awaited()

        # Explicit backend='cdp' opts into CDP
        fake_cdp = MagicMock()
        fake_cdp.list_tabs = AsyncMock(return_value=[{"id": "cdp1", "url": "https://cdp.example"}])
        with patch("zelyr.tools.browser_cdp.CDPBrowserClient", return_value=fake_cdp):
            res_cdp = await tool.execute(action="list_tabs", backend="cdp")
            assert res_cdp.success is True
            fake_cdp.list_tabs.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. CLI `zelyr browser` Commands
# ---------------------------------------------------------------------------


class TestBrowserCLICommands:
    def test_cli_install_status_uninstall_roundtrip(self, tmp_path: Path, capsys, monkeypatch):
        from zelyr.cli.main import _build_parser, cmd_browser

        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
        parser = _build_parser()
        prof = tmp_path / "cli_chr"

        # 1. install-host
        args_inst = parser.parse_args(["browser", "install-host", "--user-data-dir", str(prof), "--json"])
        cmd_browser(args_inst)
        inst_out = json.loads(capsys.readouterr().out)
        assert inst_out["state"] == "installed"
        assert Path(inst_out["manifest_path"]).is_file()

        # 2. status
        args_stat = parser.parse_args(["browser", "status", "--user-data-dir", str(prof), "--json"])
        cmd_browser(args_stat)
        stat_out = json.loads(capsys.readouterr().out)
        assert stat_out["install_state"] == "installed"
        assert stat_out["connection_state"] == "disconnected"

        # 3. uninstall-host
        args_un = parser.parse_args(["browser", "uninstall-host", "--user-data-dir", str(prof), "--json"])
        cmd_browser(args_un)
        un_out = json.loads(capsys.readouterr().out)
        assert un_out["status"] == "uninstalled"
        assert un_out["removed_manifest"] is True
        assert un_out["removed_launcher"] is True
