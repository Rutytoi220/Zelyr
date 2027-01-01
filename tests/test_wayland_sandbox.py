"""Unit tests for the opt-in Headless Wayland Sandbox."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
from pathlib import Path
from typing import List
from unittest.mock import MagicMock

import pytest

from zelyr.core.wayland_sandbox import (
    HeadlessWaylandError,
    HeadlessWaylandSession,
    detect_headless_backend,
)


def test_backend_detection_order_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _which_all(name: str) -> str | None:
        return {"Hyprland": "/usr/bin/Hyprland", "cage": "/usr/bin/cage", "weston": "/usr/bin/weston"}.get(name)

    monkeypatch.setattr("shutil.which", _which_all)
    assert detect_headless_backend() == ("weston", "/usr/bin/weston")

    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/cage" if n in ("cage", "Hyprland") else None)
    assert detect_headless_backend() == ("cage", "/usr/bin/cage")

    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/Hyprland" if n == "Hyprland" else None)
    assert detect_headless_backend() == ("Hyprland", "/usr/bin/Hyprland")

    monkeypatch.setattr("shutil.which", lambda _n: None)
    assert detect_headless_backend() is None
    with pytest.raises(HeadlessWaylandError) as exc_info:
        HeadlessWaylandSession().start()
    assert exc_info.value.code == "no_backend"
    assert "install" in exc_info.value.install_hint.lower()


def test_isolated_runtime_dir_and_cleanup_on_normal_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-live-host")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "live-sig")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/Hyprland" if n == "Hyprland" else None)

    captured_env: dict[str, str] = {}
    killed_signals: List[int] = []
    proc = MagicMock()
    proc.pid = 424242
    proc.poll.return_value = None
    proc.wait.return_value = 0

    def _fake_popen(cmd, **kwargs):
        nonlocal captured_env
        captured_env = dict(kwargs["env"])
        assert kwargs.get("start_new_session") is True
        rdir = Path(captured_env["XDG_RUNTIME_DIR"])
        assert stat.S_IMODE(rdir.stat().st_mode) == 0o700
        (rdir / "wayland-1").write_text("", encoding="utf-8")
        sig_dir = rdir / "hypr" / "iso_sig_01"
        sig_dir.mkdir(parents=True)
        (sig_dir / ".socket.sock").write_text("", encoding="utf-8")
        return proc

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda _pgid, sig: killed_signals.append(sig))

    with HeadlessWaylandSession(startup_timeout=1.0) as sess:
        rdir = sess.runtime_dir
        assert rdir is not None and rdir.is_dir()
        ov = sess.env_overrides()
        assert ov["XDG_RUNTIME_DIR"] == str(rdir)
        assert ov["WAYLAND_DISPLAY"] == "wayland-1"
        assert ov["HYPRLAND_INSTANCE_SIGNATURE"] == "iso_sig_01"
        assert captured_env["WLR_BACKENDS"] == "headless"
        assert captured_env["WLR_LIBINPUT_NO_DEVICES"] == "1"
        # Host env must remain untouched.
        assert os.environ["WAYLAND_DISPLAY"] == "wayland-live-host"
        assert os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "live-sig"
        assert os.environ["XDG_RUNTIME_DIR"] == "/run/user/1000"

    assert signal.SIGTERM in killed_signals
    assert rdir is not None and not rdir.exists()


def test_cleanup_on_exception_and_sigkill_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/weston" if n == "weston" else None)

    killed_signals: List[int] = []
    proc = MagicMock()
    proc.pid = 515151
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("weston", 0.1), 0]

    def _fake_popen(cmd, **kwargs):
        assert "--backend=headless-backend.so" in cmd
        rdir = Path(kwargs["env"]["XDG_RUNTIME_DIR"])
        (rdir / "wayland-0").write_text("", encoding="utf-8")
        return proc

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda _pgid, sig: killed_signals.append(sig))

    rdir_seen: Path | None = None
    with pytest.raises(ValueError, match="boom"):
        with HeadlessWaylandSession(startup_timeout=1.0, shutdown_timeout=0.1) as sess:
            rdir_seen = sess.runtime_dir
            raise ValueError("boom")

    assert killed_signals == [signal.SIGTERM, signal.SIGKILL]
    assert rdir_seen is not None and not rdir_seen.exists()


def test_startup_timeout_cleans_up_process_and_temp_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/cage" if n == "cage" else None)

    killed_signals: List[int] = []
    rdirs: List[Path] = []
    proc = MagicMock()
    proc.pid = 616161
    proc.poll.return_value = None
    proc.wait.return_value = 0

    def _fake_popen(cmd, **kwargs):
        rdirs.append(Path(kwargs["env"]["XDG_RUNTIME_DIR"]))
        return proc

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda _pgid, sig: killed_signals.append(sig))

    with pytest.raises(HeadlessWaylandError) as exc_info:
        HeadlessWaylandSession(startup_timeout=0.5).start()

    assert exc_info.value.code == "startup_timeout"
    assert signal.SIGTERM in killed_signals
    assert len(rdirs) == 1 and not rdirs[0].exists()


def test_auto_mode_falls_back_after_early_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.which",
        lambda n: {"weston": "/usr/bin/weston", "cage": "/usr/bin/cage"}.get(n),
    )

    seen_cmds: List[List[str]] = []
    seen_rdirs: List[Path] = []
    first_proc = MagicMock()
    first_proc.pid = 717171
    first_proc.poll.return_value = -6
    first_proc.returncode = -6

    second_proc = MagicMock()
    second_proc.pid = 727272
    second_proc.poll.return_value = None
    second_proc.wait.return_value = 0

    def _fake_popen(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        rdir = Path(kwargs["env"]["XDG_RUNTIME_DIR"])
        seen_rdirs.append(rdir)
        if cmd[0] == "/usr/bin/weston":
            assert "--no-config" in cmd
            return first_proc
        (rdir / "wayland-2").write_text("", encoding="utf-8")
        return second_proc

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda _pgid, _sig: None)

    with HeadlessWaylandSession(startup_timeout=1.0) as sess:
        assert sess.active_backend == "cage"
        assert sess.wayland_display == "wayland-2"
        # First failed attempt's temp dir must already be cleaned up.
        assert not seen_rdirs[0].exists()
        assert seen_rdirs[1].is_dir()

    assert not seen_rdirs[1].exists()
    assert [c[0] for c in seen_cmds] == ["/usr/bin/weston", "/usr/bin/cage"]


def test_explicit_backend_does_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.which",
        lambda n: {"weston": "/usr/bin/weston", "Hyprland": "/usr/bin/Hyprland"}.get(n),
    )
    seen_cmds: List[List[str]] = []
    proc = MagicMock()
    proc.pid = 818181
    proc.poll.return_value = -6
    proc.returncode = -6

    def _fake_popen(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        return proc

    monkeypatch.setattr("subprocess.Popen", _fake_popen)

    with pytest.raises(HeadlessWaylandError) as exc_info:
        HeadlessWaylandSession(backend="Hyprland", startup_timeout=1.0).start()

    assert exc_info.value.code == "compositor_exited"
    assert [c[0] for c in seen_cmds] == ["/usr/bin/Hyprland"]
