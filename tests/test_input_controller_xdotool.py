"""Regression tests for WaylandInputController xdotool preference and X11 auto-routing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from zelyr.tools.input_controller import InputController


def test_explicit_xdotool_preference_moves_and_clicks_without_uinput(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    monkeypatch.setenv("DISPLAY", ":98")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fake-sig")

    ic = InputController()
    ic.backend_preference = "xdotool"
    ic.xdotool_bin = "/usr/bin/xdotool"
    ic._runner = lambda cmd, **_kw: (calls.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    ic._ensure_display_session = lambda: None
    ic.validate_coordinates = lambda x, y, **_kw: (int(x), int(y))
    ic._get_uinput = lambda: (_ for _ in ()).throw(AssertionError("uinput must not be called"))

    assert ic.mouse_move(145, 145) == (145, 145)
    ic.mouse_click("left")
    assert calls == [
        ["/usr/bin/xdotool", "mousemove", "--sync", "145", "145"],
        ["/usr/bin/xdotool", "click", "--repeat", "1", "1"],
    ]


def test_auto_mode_prefers_xdotool_on_explicit_x11_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    monkeypatch.setenv("DISPLAY", ":98")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "stale-hypr-sig")

    ic = InputController()
    ic.backend_preference = "auto"
    ic.xdotool_bin = "/usr/bin/xdotool"
    ic._runner = lambda cmd, **_kw: (calls.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    ic._ensure_display_session = lambda: None
    ic.validate_coordinates = lambda x, y, **_kw: (int(x), int(y))
    ic._get_uinput = lambda: (_ for _ in ()).throw(AssertionError("uinput must not be called on explicit X11 session"))

    assert ic.mouse_move(145, 145) == (145, 145)
    ic.mouse_click("left")
    assert calls == [
        ["/usr/bin/xdotool", "mousemove", "--sync", "145", "145"],
        ["/usr/bin/xdotool", "click", "--repeat", "1", "1"],
    ]
