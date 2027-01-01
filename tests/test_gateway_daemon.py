"""Tests for detached gateway daemon, autostart unit management, CLI defaults, and /gateway slash commands."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys

from zelyr.engine.gateway import GatewayConfigStore
from zelyr.engine.gateway_daemon import (
    format_gateway_slash_command,
    get_gateway_autostart_status,
    get_gateway_daemon_status,
    read_gateway_logs,
    set_gateway_autostart,
    start_gateway_daemon,
    stop_gateway_daemon,
)


def test_daemon_start_already_running_stop_and_stale_pid(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "gw_daemon"
    token = GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)["bearer_token"]

    alive = False
    spawned_cmds: list[list[str]] = []

    class FakeProc:
        pid = 43210

        def poll(self):
            return None

    def fake_spawn(cmd, *, log_path: Path, env: dict):
        nonlocal alive
        spawned_cmds.append(list(cmd))
        log_path.write_text("gateway listening on 127.0.0.1:41146\n", encoding="utf-8")
        alive = True
        return FakeProc()

    res1 = start_gateway_daemon(
        config_dir=cfg_dir,
        spawner=fake_spawn,
        is_alive_fn=lambda pid: alive and pid == 43210,
        health_probe=lambda _h, _p: alive,
    )
    assert res1["ok"] is True
    assert res1["status"] == "started"
    assert res1["pid"] == 43210
    assert "--foreground" in spawned_cmds[0]
    assert "--no-token" in spawned_cmds[0]
    assert token not in " ".join(spawned_cmds[0])
    assert token not in read_gateway_logs(config_dir=cfg_dir)

    if os.name == "posix":
        assert (Path(res1["pid_path"]).stat().st_mode & 0o777) == 0o600
        assert (Path(res1["log_path"]).stat().st_mode & 0o777) == 0o600

    # Calling start again while alive & healthy returns already_running without respawning
    res2 = start_gateway_daemon(
        config_dir=cfg_dir,
        spawner=fake_spawn,
        is_alive_fn=lambda pid: alive and pid == 43210,
        health_probe=lambda _h, _p: alive,
    )
    assert res2["status"] == "already_running"
    assert len(spawned_cmds) == 1

    # Stop sends SIGTERM and removes PID file
    sigs: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        nonlocal alive
        sigs.append((pid, sig))
        alive = False

    stop_res = stop_gateway_daemon(
        config_dir=cfg_dir,
        kill_fn=fake_kill,
        is_alive_fn=lambda pid: alive and pid == 43210,
    )
    assert stop_res["status"] == "stopped"
    assert sigs == [(43210, signal.SIGTERM)]
    assert not (cfg_dir / "gateway.pid").exists()

    # Stale PID file is cleaned up cleanly
    (cfg_dir / "gateway.pid").write_text("999999", encoding="utf-8")
    st = get_gateway_daemon_status(
        config_dir=cfg_dir,
        is_alive_fn=lambda _pid: False,
        health_probe=lambda _h, _p: False,
        autostart_status_fn=lambda: {"enabled": False},
    )
    assert st["running"] is False
    assert st["pid"] is None
    assert not (cfg_dir / "gateway.pid").exists()


def test_autostart_linux_systemd_and_macos_launchd(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], _timeout: float = 5.0):
        calls.append(list(cmd))
        out = "enabled\n" if "is-enabled" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    sys_dir = tmp_path / "systemd" / "user"
    res_on = set_gateway_autostart(
        True,
        platform_name="linux",
        runner=fake_runner,
        systemd_dir=sys_dir,
        config_dir=tmp_path / "cfg",
        executable="/usr/bin/python3",
    )
    assert res_on["ok"] is True
    assert res_on["enabled"] is True
    unit = sys_dir / "zelyr-gateway.service"
    assert unit.exists()
    unit_text = unit.read_text(encoding="utf-8")
    assert "gateway serve --foreground --no-token" in unit_text
    assert "Restart=on-failure" in unit_text

    st = get_gateway_autostart_status(platform_name="linux", runner=fake_runner, systemd_dir=sys_dir)
    assert st["enabled"] is True

    res_off = set_gateway_autostart(False, platform_name="linux", runner=fake_runner, systemd_dir=sys_dir)
    assert res_off["ok"] is True
    assert res_off["enabled"] is False
    assert not unit.exists()

    # macOS LaunchAgent
    la_dir = tmp_path / "LaunchAgents"
    res_mac = set_gateway_autostart(
        True,
        platform_name="darwin",
        runner=fake_runner,
        launchagents_dir=la_dir,
        config_dir=tmp_path / "cfg",
        executable="/usr/bin/python3",
    )
    assert res_mac["ok"] is True
    plist = la_dir / "org.zelyr.gateway.plist"
    assert plist.exists()
    assert "org.zelyr.gateway" in plist.read_text(encoding="utf-8")
    res_mac_off = set_gateway_autostart(False, platform_name="darwin", runner=fake_runner, launchagents_dir=la_dir)
    assert res_mac_off["enabled"] is False
    assert not plist.exists()


def test_cli_bare_gateway_defaults_to_detached_start(tmp_path: Path, monkeypatch) -> None:
    from zelyr.cli import main as cli_main
    from zelyr.engine import gateway as gw_mod
    from zelyr.engine import gateway_daemon as daemon_mod

    cfg_dir = tmp_path / "gw_cli"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)

    started: list[dict] = []
    monkeypatch.setattr(
        daemon_mod,
        "start_gateway_daemon",
        lambda **kw: started.append(kw) or {
            "ok": True,
            "status": "started",
            "pid": 1111,
            "host": "127.0.0.1",
            "port": 41146,
            "local_url": "http://127.0.0.1:41146/",
            "phone_ip_url": None,
            "log_path": str(cfg_dir / "logs" / "gateway.log"),
            "config_path": str(cfg_dir / "gateway.json"),
        },
    )
    monkeypatch.setattr(gw_mod, "ensure_tailscale_serve", lambda _p, https_port=None: {"status": "unavailable"})

    printed: list[str] = []
    monkeypatch.setattr(cli_main, "_print", lambda m: printed.append(str(m)))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

    args = cli_main._build_parser().parse_args(["gateway"])
    cli_main.cmd_gateway(args)
    assert len(started) == 1
    assert "started in background (pid=1111)" in "\n".join(printed)


def test_gateway_slash_command_helper(monkeypatch) -> None:
    from zelyr.engine import gateway_daemon as daemon_mod

    monkeypatch.setattr(
        daemon_mod,
        "get_gateway_daemon_status",
        lambda **_kw: {
            "running": True,
            "pid": 2222,
            "local_url": "http://127.0.0.1:41146/",
            "phone_ip_url": "http://100.100.33.1:41146/",
            "log_path": "/tmp/gateway.log",
            "autostart": {"enabled": True},
        },
    )
    monkeypatch.setattr(
        daemon_mod,
        "start_gateway_daemon",
        lambda **_kw: {"ok": True, "status": "started", "pid": 2222, "local_url": "http://127.0.0.1:41146/", "phone_ip_url": None},
    )
    monkeypatch.setattr(daemon_mod, "stop_gateway_daemon", lambda **_kw: {"ok": True, "status": "stopped", "pid": 2222})

    assert "running (pid=2222)" in format_gateway_slash_command("status")
    assert "autostart=enabled" in format_gateway_slash_command("")
    assert "started (pid=2222)" in format_gateway_slash_command("start")
    assert "Stopped (pid=2222)" in format_gateway_slash_command("stop")


def test_python_dash_m_zelyr_help() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "zelyr", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert proc.returncode == 0
    assert "gateway" in proc.stdout


def test_start_gateway_daemon_fails_fast_on_early_exit(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "gw_failfast"
    GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)

    class DeadProc:
        pid = 54321

        def poll(self):
            return 1

    def fake_spawn(_cmd, *, log_path: Path, env: dict):
        log_path.write_text("Traceback: boom on startup\n", encoding="utf-8")
        return DeadProc()

    res = start_gateway_daemon(
        config_dir=cfg_dir,
        spawner=fake_spawn,
        health_probe=lambda _h, _p: False,
        timeout=5.0,
    )
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert "code=1" in res["error"]
    assert "boom on startup" in res["log_tail"]
    assert not (cfg_dir / "gateway.pid").exists()


def test_daemon_status_resolves_listening_pid_when_pid_file_missing(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "gw_nopid"
    GatewayConfigStore(cfg_dir).setup(host="127.0.0.1", port=41146)
    assert not (cfg_dir / "gateway.pid").exists()

    st = get_gateway_daemon_status(
        config_dir=cfg_dir,
        health_probe=lambda _h, _p: True,
        autostart_status_fn=lambda: {"enabled": False},
        pid_resolver=lambda port: 2184 if port == 41146 else None,
    )
    assert st["running"] is True
    assert st["pid"] == 2184
