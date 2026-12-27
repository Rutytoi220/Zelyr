"""Unit tests for rotated/HiDPI monitor mapping, cursor correction, and frame delta."""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from zelyr.tools.desktop_control import DesktopAutomationTool
from zelyr.tools.screen_perception import (
    _normalize_monitor_record,
    compute_frame_delta,
    map_screenshot_to_desktop,
)


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (80, 60)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestMonitorTransformAndMapping:
    def test_rotated_monitor_swaps_logical_dimensions(self) -> None:
        raw_dp1 = {
            "id": 1,
            "name": "DP-1",
            "x": 1920,
            "y": 0,
            "width": 1920,
            "height": 1080,
            "scale": 1,
            "transform": 1,
        }
        norm = _normalize_monitor_record(raw_dp1)
        assert norm["logical_width"] == 1080
        assert norm["logical_height"] == 1920
        assert norm["transform"] == 1

    def test_hidpi_scale_and_downscaled_screenshot_mapping(self) -> None:
        raw = {
            "id": 0,
            "name": "eDP-1",
            "x": 100,
            "y": 50,
            "width": 2560,
            "height": 1600,
            "scale": 2.0,
            "transform": 0,
        }
        # logical is 1280x800; screenshot is downscaled 640x400
        lx, ly = map_screenshot_to_desktop(320, 200, 640, 400, raw)
        assert (lx, ly) == (740, 450)


class TestFrameDelta:
    def test_identical_frames_report_unchanged(self) -> None:
        frame = _png_bytes((20, 20, 20))
        res = compute_frame_delta(frame, frame)
        assert res["screen_changed"] is False
        assert res["changed_ratio"] == 0.0

    def test_different_frames_report_changed_ratio(self) -> None:
        b = _png_bytes((20, 20, 20))
        a = _png_bytes((220, 220, 220))
        res = compute_frame_delta(b, a)
        assert res["screen_changed"] is True
        assert res["changed_ratio"] > 0.9


class TestCursorErrorCorrection:
    @pytest.mark.asyncio
    async def test_bounded_correction_triggers_when_error_exceeds_tolerance(self) -> None:
        fake_ipc = MagicMock()
        # First read is off by (+10, -8); after correction lands exact (0, 0)
        fake_ipc.get_cursor_pos = AsyncMock(side_effect=[(510, 292), (500, 300)])
        fake_ctrl = MagicMock()
        fake_ctrl.mouse_move = MagicMock(return_value=(490, 308))

        tool = DesktopAutomationTool(wayland_controller=fake_ctrl, ipc_client=fake_ipc)
        actual, err = await tool._verify_and_correct_cursor(500, 300, monitors=[], tolerance_px=2)

        assert fake_ctrl.mouse_move.call_count == 1
        assert actual == [500, 300]
        assert err == [0, 0]
