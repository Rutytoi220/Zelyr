"""Detached background daemon, log reader, and OS startup manager for `zelyr gateway`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional
import urllib.request

from zelyr.engine.gateway import GatewayConfigStore, detect_tailscale_ipv4

SYSTEMD_SERVICE_NAME = "zelyr-gateway.service"
LAUNCHD_LABEL = "org.zelyr.gateway"


def _write_private_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name == "logs":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _gateway_paths(config_dir: Optional[Any] = None) -> tuple[GatewayConfigStore, Path, Path]:
    store = GatewayConfigStore(config_dir)
    base_dir = store.path.parent
    pid_path = base_dir / "gateway.pid"
    log_path = base_dir / "logs" / "gateway.log"
    return store, pid_path, log_path


def _read_pid_record(pid_path: Path) -> Optional[Dict[str, Any]]:
    if not pid_path.exists():
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("pid"), int):
            return data
    except Exception:
        pass
    if raw.isdigit():
        return {"pid": int(raw)}
    return None


def _default_is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _default_health_probe(host: str, port: int, timeout: float = 0.6) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "127.0.0.1", "localhost", "") else host
    url = f"http://{probe_host}:{int(port)}/v1/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return getattr(resp, "status", 0) == 200
    except Exception:
        return False


def _default_runner(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=False,
    )


def _systemd_unit_path(systemd_dir: Optional[Path] = None) -> Path:
    base = Path(systemd_dir) if systemd_dir is not None else (Path.home() / ".config" / "systemd" / "user")
    return base / SYSTEMD_SERVICE_NAME


def _launchd_plist_path(launchagents_dir: Optional[Path] = None) -> Path:
    base = Path(launchagents_dir) if launchagents_dir is not None else (Path.home() / "Library" / "LaunchAgents")
    return base / f"{LAUNCHD_LABEL}.plist"


def _windows_startup_path(startup_dir: Optional[Path] = None) -> Path:
    if startup_dir is not None:
        return Path(startup_dir) / "zelyr-gateway.cmd"
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "zelyr-gateway.cmd"


def get_gateway_autostart_status(
    *,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[[list[str], float], Any]] = None,
    systemd_dir: Optional[Path] = None,
    launchagents_dir: Optional[Path] = None,
    startup_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return OS startup integration status without modifying host state."""
    plat = platform_name or sys.platform
    run = runner or _default_runner

    if plat.startswith("linux"):
        unit = _systemd_unit_path(systemd_dir)
        installed = unit.exists()
        enabled = False
        detail = "Not configured"
        if runner is None and shutil.which("systemctl") is None:
            return {"ok": True, "platform": "linux", "supported": False, "installed": installed, "enabled": False, "unit_path": str(unit), "detail": "systemctl not found"}
        if installed:
            try:
                proc = run(["systemctl", "--user", "is-enabled", SYSTEMD_SERVICE_NAME], 3.0)
                out = (getattr(proc, "stdout", "") or "").strip()
                enabled = getattr(proc, "returncode", 1) == 0 and out == "enabled"
                detail = out or (getattr(proc, "stderr", "") or "").strip() or "disabled"
            except Exception as exc:
                detail = str(exc)
        return {"ok": True, "platform": "linux", "supported": True, "installed": installed, "enabled": enabled, "unit_path": str(unit), "detail": detail}

    if plat == "darwin":
        plist = _launchd_plist_path(launchagents_dir)
        return {"ok": True, "platform": "darwin", "supported": True, "installed": plist.exists(), "enabled": plist.exists(), "unit_path": str(plist), "detail": "LaunchAgent installed" if plist.exists() else "Not configured"}

    if plat in ("win32", "cygwin"):
        cmd_file = _windows_startup_path(startup_dir)
        return {"ok": True, "platform": "windows", "supported": True, "installed": cmd_file.exists(), "enabled": cmd_file.exists(), "unit_path": str(cmd_file), "detail": "Startup script installed" if cmd_file.exists() else "Not configured"}

    return {"ok": True, "platform": plat, "supported": False, "installed": False, "enabled": False, "detail": f"Unsupported platform: {plat}"}


def set_gateway_autostart(
    enabled: bool,
    *,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[[list[str], float], Any]] = None,
    systemd_dir: Optional[Path] = None,
    launchagents_dir: Optional[Path] = None,
    startup_dir: Optional[Path] = None,
    config_dir: Optional[Any] = None,
    executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Enable or disable launch-on-login for the Zelyr gateway."""
    plat = platform_name or sys.platform
    run = runner or _default_runner
    py_exe = executable or sys.executable
    _, _, log_path = _gateway_paths(config_dir)

    if plat.startswith("linux"):
        unit = _systemd_unit_path(systemd_dir)
        if runner is None and shutil.which("systemctl") is None:
            return {"ok": False, "enabled": False, "unit_path": str(unit), "error": "systemctl not available; cannot configure systemd user service."}
        if enabled:
            unit.parent.mkdir(parents=True, exist_ok=True)
            env_line = f'Environment="ZELYR_CONFIG_DIR={Path(config_dir)}"\n' if config_dir is not None else ""
            unit_text = (
                "[Unit]\n"
                "Description=Zelyr Mobile & Tailscale Gateway\n"
                "After=network-online.target\n\n"
                "[Service]\n"
                "Type=simple\n"
                f"{env_line}"
                f'ExecStart="{py_exe}" -m zelyr gateway serve --foreground --no-token\n'
                "Restart=on-failure\n"
                "RestartSec=3\n\n"
                "[Install]\n"
                "WantedBy=default.target\n"
            )
            unit.write_text(unit_text, encoding="utf-8")
            try:
                run(["systemctl", "--user", "daemon-reload"], 5.0)
                proc = run(["systemctl", "--user", "enable", "--now", SYSTEMD_SERVICE_NAME], 8.0)
                if getattr(proc, "returncode", 1) != 0:
                    err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "systemctl enable failed").strip()
                    return {"ok": False, "enabled": False, "unit_path": str(unit), "error": err}
            except Exception as exc:
                return {"ok": False, "enabled": False, "unit_path": str(unit), "error": str(exc)}
            return {"ok": True, "enabled": True, "unit_path": str(unit), "message": f"Enabled {SYSTEMD_SERVICE_NAME}"}

        try:
            if unit.exists():
                run(["systemctl", "--user", "disable", "--now", SYSTEMD_SERVICE_NAME], 8.0)
                unit.unlink(missing_ok=True)
                run(["systemctl", "--user", "daemon-reload"], 5.0)
        except Exception as exc:
            return {"ok": False, "enabled": False, "unit_path": str(unit), "error": str(exc)}
        return {"ok": True, "enabled": False, "unit_path": str(unit), "message": f"Disabled {SYSTEMD_SERVICE_NAME}"}

    if plat == "darwin":
        plist = _launchd_plist_path(launchagents_dir)
        if enabled:
            plist.parent.mkdir(parents=True, exist_ok=True)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            plist_text = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n'
                f"  <key>Label</key><string>{LAUNCHD_LABEL}</string>\n"
                "  <key>ProgramArguments</key><array>\n"
                f"    <string>{py_exe}</string><string>-m</string><string>zelyr</string>"
                "<string>gateway</string><string>serve</string><string>--foreground</string><string>--no-token</string>\n"
                "  </array>\n"
                "  <key>RunAtLoad</key><true/>\n"
                "  <key>KeepAlive</key><true/>\n"
                f"  <key>StandardOutPath</key><string>{log_path}</string>\n"
                f"  <key>StandardErrorPath</key><string>{log_path}</string>\n"
                "</dict></plist>\n"
            )
            plist.write_text(plist_text, encoding="utf-8")
            try:
                proc = run(["launchctl", "load", "-w", str(plist)], 5.0)
                if getattr(proc, "returncode", 1) != 0:
                    err = (getattr(proc, "stderr", "") or "launchctl load failed").strip()
                    return {"ok": False, "enabled": False, "unit_path": str(plist), "error": err}
            except Exception as exc:
                return {"ok": False, "enabled": False, "unit_path": str(plist), "error": str(exc)}
            return {"ok": True, "enabled": True, "unit_path": str(plist), "message": f"Enabled {LAUNCHD_LABEL}"}

        try:
            if plist.exists():
                run(["launchctl", "unload", "-w", str(plist)], 5.0)
                plist.unlink(missing_ok=True)
        except Exception as exc:
            return {"ok": False, "enabled": False, "unit_path": str(plist), "error": str(exc)}
        return {"ok": True, "enabled": False, "unit_path": str(plist), "message": f"Disabled {LAUNCHD_LABEL}"}

    if plat in ("win32", "cygwin"):
        cmd_file = _windows_startup_path(startup_dir)
        if enabled:
            cmd_file.parent.mkdir(parents=True, exist_ok=True)
            cmd_file.write_text(
                f'@echo off\r\nstart "" /B "{py_exe}" -m zelyr gateway serve --foreground --no-token\r\n',
                encoding="utf-8",
            )
            return {"ok": True, "enabled": True, "unit_path": str(cmd_file), "message": f"Created {cmd_file}"}
        cmd_file.unlink(missing_ok=True)
        return {"ok": True, "enabled": False, "unit_path": str(cmd_file), "message": f"Removed {cmd_file}"}

    return {"ok": False, "enabled": False, "error": f"Autostart not supported on {plat}"}


def read_gateway_logs(lines: int = 50, *, config_dir: Optional[Any] = None) -> str:
    """Return the tail of ``logs/gateway.log``."""
    _, _, log_path = _gateway_paths(config_dir)
    if not log_path.exists():
        return ""
    try:
        all_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    limit = max(1, min(int(lines), 500))
    return "\n".join(all_lines[-limit:])


def _find_listening_pid(port: int) -> Optional[int]:
    """Best-effort lookup of the local PID listening on TCP ``port`` via ``ss -tlnp``."""
    import re

    ss_bin = shutil.which("ss")
    if not ss_bin:
        return None
    try:
        proc = subprocess.run(
            [ss_bin, "-tlnp"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return None
    target = f":{int(port)}"
    for line in (proc.stdout or "").splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        local_addr = cols[3]
        if not local_addr.endswith(target):
            continue
        m = re.search(r"pid=(\d+)", line)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def get_gateway_daemon_status(
    *,
    config_dir: Optional[Any] = None,
    is_alive_fn: Optional[Callable[[int], bool]] = None,
    health_probe: Optional[Callable[[str, int], bool]] = None,
    autostart_status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    pid_resolver: Optional[Callable[[int], Optional[int]]] = None,
) -> Dict[str, Any]:
    """Inspect whether the detached gateway daemon is alive and healthy."""
    store, pid_path, log_path = _gateway_paths(config_dir)
    cfg = store.load()
    rec = _read_pid_record(pid_path) or {}
    pid = rec.get("pid")
    host = str(rec.get("host") or cfg.get("host") or "127.0.0.1")
    port = int(rec.get("port") or cfg.get("port") or 41146)

    alive_fn = is_alive_fn or _default_is_pid_alive
    probe_fn = health_probe or _default_health_probe

    pid_alive = bool(pid and alive_fn(int(pid)))
    if pid and not pid_alive:
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        pid = None

    healthy = bool(probe_fn(host, port)) if (pid_alive or not pid) else False
    if healthy and pid is None:
        resolver = pid_resolver or _find_listening_pid
        try:
            pid = resolver(port)
        except Exception:
            pid = None
    running = bool(pid_alive and healthy) or healthy
    ts_ip = detect_tailscale_ipv4() if host in ("127.0.0.1", "localhost") else None

    auto = autostart_status_fn() if autostart_status_fn is not None else get_gateway_autostart_status()
    return {
        "ok": True,
        "running": running,
        "pid": pid,
        "host": host,
        "port": port,
        "local_url": f"http://{host}:{port}/",
        "phone_ip_url": f"http://{ts_ip}:{port}/" if ts_ip else None,
        "config_path": str(store.path),
        "pid_path": str(pid_path),
        "log_path": str(log_path),
        "autostart": auto,
    }


def start_gateway_daemon(
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    no_tailscale: bool = False,
    https_port: Optional[int] = None,
    config_dir: Optional[Any] = None,
    spawner: Optional[Callable[..., Any]] = None,
    is_alive_fn: Optional[Callable[[int], bool]] = None,
    health_probe: Optional[Callable[[str, int], bool]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Start `zelyr gateway serve --foreground` detached in the background."""
    store, pid_path, log_path = _gateway_paths(config_dir)
    cfg = store.load()
    eff_host = str(host or cfg.get("host") or "127.0.0.1")
    eff_port = int(port or cfg.get("port") or 41146)

    existing = get_gateway_daemon_status(
        config_dir=config_dir,
        is_alive_fn=is_alive_fn,
        health_probe=health_probe,
        autostart_status_fn=lambda: {},
    )
    if existing["running"] and int(existing["port"]) == eff_port:
        existing["status"] = "already_running"
        return existing

    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(log_path.parent, 0o700)
    except OSError:
        pass
    # Touch log file with 0o600 before opening for append.
    if not log_path.exists():
        _write_private_file(log_path, "")

    cmd = [sys.executable, "-m", "zelyr", "gateway", "serve", "--foreground", "--no-token"]
    if host:
        cmd.extend(["--host", eff_host])
    if port is not None:
        cmd.extend(["--port", str(eff_port)])
    if no_tailscale:
        cmd.append("--no-tailscale")
    if https_port is not None:
        cmd.extend(["--https-port", str(int(https_port))])

    env = os.environ.copy()
    if config_dir is not None:
        env["ZELYR_CONFIG_DIR"] = str(Path(config_dir))

    probe_fn = health_probe or _default_health_probe
    if spawner is not None:
        proc = spawner(cmd, log_path=log_path, env=env)
    else:
        log_f = open(log_path, "ab")
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        finally:
            log_f.close()

    pid = int(getattr(proc, "pid", 0) or 0)
    _write_private_file(pid_path, json.dumps({"pid": pid, "host": eff_host, "port": eff_port}))

    deadline = time.monotonic() + max(0.2, float(timeout))
    healthy = False
    early_rc: Optional[int] = None
    while time.monotonic() < deadline:
        if probe_fn(eff_host, eff_port):
            healthy = True
            break
        poll_rc = proc.poll() if hasattr(proc, "poll") else None
        if poll_rc is not None:
            early_rc = int(poll_rc)
            break
        time.sleep(0.1)

    if not healthy:
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        tail = read_gateway_logs(25, config_dir=config_dir)
        err_msg = (
            f"Gateway exited early (code={early_rc}): {tail.splitlines()[-1]}"
            if early_rc is not None and tail.strip()
            else (
                f"Gateway exited early with code {early_rc}."
                if early_rc is not None
                else "Gateway did not pass /v1/health within timeout."
            )
        )
        return {
            "ok": False,
            "status": "failed",
            "pid": pid,
            "host": eff_host,
            "port": eff_port,
            "log_path": str(log_path),
            "error": err_msg,
            "log_tail": tail,
        }

    ts_ip = detect_tailscale_ipv4() if eff_host in ("127.0.0.1", "localhost") and not host and not no_tailscale else None
    return {
        "ok": True,
        "status": "started",
        "running": True,
        "pid": pid,
        "host": eff_host,
        "port": eff_port,
        "local_url": f"http://{eff_host}:{eff_port}/",
        "phone_ip_url": f"http://{ts_ip}:{eff_port}/" if ts_ip else None,
        "config_path": str(store.path),
        "pid_path": str(pid_path),
        "log_path": str(log_path),
    }


def stop_gateway_daemon(
    *,
    config_dir: Optional[Any] = None,
    kill_fn: Optional[Callable[[int, int], None]] = None,
    is_alive_fn: Optional[Callable[[int], bool]] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Stop the background gateway daemon and clean up ``gateway.pid``."""
    store, pid_path, _ = _gateway_paths(config_dir)
    rec = _read_pid_record(pid_path)
    pid: Optional[int] = int(rec["pid"]) if rec and isinstance(rec.get("pid"), int) else None
    if pid is None and config_dir is None:
        try:
            cfg = store.load()
            port = int(cfg.get("port") or 41146)
            pid = _find_listening_pid(port)
        except Exception:
            pid = None
    if pid is None:
        pid_path.unlink(missing_ok=True)
        return {"ok": True, "status": "not_running", "pid": None}

    alive_fn = is_alive_fn or _default_is_pid_alive
    send_sig = kill_fn or os.kill

    if not alive_fn(pid):
        pid_path.unlink(missing_ok=True)
        return {"ok": True, "status": "not_running", "pid": None}

    try:
        send_sig(pid, signal.SIGTERM)
    except ProcessLookupError:
        pid_path.unlink(missing_ok=True)
        return {"ok": True, "status": "stopped", "pid": pid}

    deadline = time.monotonic() + max(0.1, float(timeout))
    while time.monotonic() < deadline:
        if not alive_fn(pid):
            break
        time.sleep(0.05)

    if alive_fn(pid) and hasattr(signal, "SIGKILL"):
        try:
            send_sig(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    pid_path.unlink(missing_ok=True)
    return {"ok": True, "status": "stopped", "pid": pid}


def restart_gateway_daemon(
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    no_tailscale: bool = False,
    https_port: Optional[int] = None,
    config_dir: Optional[Any] = None,
    spawner: Optional[Callable[..., Any]] = None,
    kill_fn: Optional[Callable[[int, int], None]] = None,
    is_alive_fn: Optional[Callable[[int], bool]] = None,
    health_probe: Optional[Callable[[str, int], bool]] = None,
) -> Dict[str, Any]:
    """Stop any running gateway daemon and start a fresh one."""
    stop_gateway_daemon(config_dir=config_dir, kill_fn=kill_fn, is_alive_fn=is_alive_fn)
    return start_gateway_daemon(
        host=host,
        port=port,
        no_tailscale=no_tailscale,
        https_port=https_port,
        config_dir=config_dir,
        spawner=spawner,
        is_alive_fn=is_alive_fn,
        health_probe=health_probe,
    )


def format_gateway_slash_command(arg_str: str = "", *, config_dir: Optional[Any] = None) -> str:
    """Handle `/gateway [status|start|stop|restart|logs|autostart on|off]` for TUI & REPL."""
    parts = [p for p in str(arg_str or "").strip().split() if p]
    sub = parts[0].lower() if parts else "status"

    if sub in ("status", ""):
        st = get_gateway_daemon_status(config_dir=config_dir)
        auto = st.get("autostart") or {}
        state_lbl = f"running (pid={st.get('pid')})" if st.get("running") else "stopped"
        auto_lbl = "enabled" if auto.get("enabled") else "disabled"
        lines = [
            f"[Gateway] {state_lbl} · autostart={auto_lbl}",
            f"  Local URL: {st.get('local_url')}",
        ]
        if st.get("phone_ip_url"):
            lines.append(f"  Phone IP:  {st['phone_ip_url']}")
        lines.append(f"  Logs:      {st.get('log_path')}")
        return "\n".join(lines)

    if sub in ("start", "restart"):
        fn = restart_gateway_daemon if sub == "restart" else start_gateway_daemon
        res = fn(config_dir=config_dir)
        if not res.get("ok"):
            return f"[Gateway] Failed: {res.get('error')} (log: {res.get('log_path')})"
        lbl = "already running" if res.get("status") == "already_running" else res.get("status", "started")
        lines = [f"[Gateway] {lbl} (pid={res.get('pid')}) · {res.get('local_url')}"]
        if res.get("phone_ip_url"):
            lines.append(f"  Phone IP: {res['phone_ip_url']}")
        return "\n".join(lines)

    if sub == "stop":
        res = stop_gateway_daemon(config_dir=config_dir)
        if res.get("status") == "stopped":
            return f"[Gateway] Stopped (pid={res.get('pid')})."
        return "[Gateway] Not running."

    if sub == "logs":
        n = 30
        if len(parts) > 1 and parts[1].isdigit():
            n = int(parts[1])
        tail = read_gateway_logs(lines=n, config_dir=config_dir)
        return f"[Gateway Logs]\n{tail}" if tail else "[Gateway Logs] (empty)"

    if sub == "autostart":
        mode = parts[1].lower() if len(parts) > 1 else "status"
        if mode in ("on", "enable", "true"):
            res = set_gateway_autostart(True, config_dir=config_dir)
        elif mode in ("off", "disable", "false"):
            res = set_gateway_autostart(False, config_dir=config_dir)
        else:
            res = get_gateway_autostart_status()
        if res.get("error"):
            return f"[Gateway] Autostart error: {res['error']}"
        return f"[Gateway] Autostart {'enabled' if res.get('enabled') else 'disabled'} ({res.get('unit_path') or res.get('detail') or 'ok'})."

    return "[Gateway] Usage: /gateway [status|start|stop|restart|logs|autostart on|off]"


__all__ = [
    "LAUNCHD_LABEL",
    "SYSTEMD_SERVICE_NAME",
    "format_gateway_slash_command",
    "get_gateway_autostart_status",
    "get_gateway_daemon_status",
    "read_gateway_logs",
    "restart_gateway_daemon",
    "set_gateway_autostart",
    "start_gateway_daemon",
    "stop_gateway_daemon",
]
