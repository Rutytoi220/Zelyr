"""Unit tests for browser detection and guided Zelyr Browser Bridge installer backend."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from zelyr.tools.browser_extension import detect_installed_browsers, install_browser_bridge


def test_detect_installed_browsers_maps_binaries():
    fake_bins = {
        "floorp": "/usr/bin/floorp",
        "google-chrome": "/usr/bin/google-chrome",
    }
    with patch("shutil.which", side_effect=lambda name: fake_bins.get(name)):
        rows = {row["browser"]: row for row in detect_installed_browsers()}

    assert set(rows.keys()) == {"firefox", "zen", "floorp", "chromium", "chrome", "brave"}
    assert rows["floorp"]["installed"] is True
    assert rows["floorp"]["family"] == "gecko"
    assert rows["floorp"]["binary"] == "/usr/bin/floorp"
    assert rows["chrome"]["installed"] is True
    assert rows["chrome"]["family"] == "chromium"
    assert rows["chrome"]["extensions_url"] == "chrome://extensions"
    assert rows["firefox"]["installed"] is False
    assert rows["brave"]["installed"] is False


def test_install_gecko_firefox_includes_amo_signing_note_and_no_launch():
    fake_xpi = Path("/tmp/test-zelyr-bridge.xpi")
    with (
        patch("shutil.which", side_effect=lambda name: "/usr/bin/firefox" if name == "firefox" else None),
        patch("subprocess.Popen") as popen,
    ):
        res = install_browser_bridge("firefox", launch=False, xpi_path=fake_xpi)

    assert res["success"] is True
    assert res["family"] == "gecko"
    assert res["launched"] is False
    assert res["launch_command"] == ["/usr/bin/firefox", str(fake_xpi)]
    assert any("AMO signing" in s for s in res["steps"])
    popen.assert_not_called()


def test_install_gecko_floorp_launch_uses_popen_without_real_browser():
    fake_xpi = Path("/tmp/test-zelyr-bridge.xpi")
    with (
        patch("shutil.which", side_effect=lambda name: "/usr/bin/floorp" if name == "floorp" else None),
        patch("subprocess.Popen") as popen,
    ):
        res = install_browser_bridge("floorp", launch=True, xpi_path=fake_xpi)

    assert res["launched"] is True
    popen.assert_called_once()
    assert popen.call_args.args[0] == ["/usr/bin/floorp", str(fake_xpi)]


def test_install_chromium_returns_unpacked_path_and_mv3_notes():
    fake_dir = Path("/tmp/zelyr-ext")
    with (
        patch("shutil.which", side_effect=lambda name: "/usr/bin/brave-browser" if name == "brave-browser" else None),
        patch("subprocess.Popen") as popen,
    ):
        res = install_browser_bridge("brave", launch=False, extension_dir=fake_dir)

    assert res["family"] == "chromium"
    assert res["extensions_url"] == "brave://extensions"
    assert res["launch_command"] == ["/usr/bin/brave-browser", "brave://extensions"]
    assert any(str(fake_dir) in s for s in res["steps"])
    assert any("background.scripts" in n for n in res["mv3_notes"])
    assert any("browser_specific_settings.gecko" in n for n in res["mv3_notes"])
    popen.assert_not_called()


def test_install_browser_bridge_rejects_unknown_browser():
    with pytest.raises(ValueError, match="Unsupported browser"):
        install_browser_bridge("safari")
