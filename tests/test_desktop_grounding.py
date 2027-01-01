"""Tests for normalized [0, 1000] grounding, crop-zoom, A11y-first resolution, and transition verification."""

from __future__ import annotations

from zelyr.agents.actuator_arbiter import resolve_grounded_target
from zelyr.core.desktop_grounder import (
    DesktopGrounder,
    GroundTarget,
    validate_pixel_target,
    verify_transition,
)
from zelyr.perception.grounding import NormBox, NormPoint, plan_zoom_crop


def test_norm_point_and_box_hidpi_roundtrip_and_clamping() -> None:
    # Out-of-bounds clamping in normalized space
    clamped = NormPoint(-50.0, 1400.0)
    assert (clamped.x, clamped.y) == (0.0, 1000.0)

    # HiDPI 2x round-trip on 1920x1080 logical (3840x2160 physical)
    pt = NormPoint(500.0, 250.0)
    px, py = pt.to_pixels(1920, 1080, scale=2.0)
    assert (px, py) == (1920, 540)
    back = NormPoint.from_pixels(px, py, 1920, 1080, scale=2.0)
    assert abs(back.x - 500.0) < 0.5
    assert abs(back.y - 250.0) < 0.5

    # Box ordering + pixel conversion
    box = NormBox(800.0, 600.0, 200.0, 100.0)
    assert (box.x1, box.y1, box.x2, box.y2) == (200.0, 100.0, 800.0, 600.0)
    assert box.to_pixels(1000, 500, scale=1.0) == (200, 50, 800, 300)

    # Fail-closed out-of-bounds physical pixel validation
    ok_in, err_in = validate_pixel_target(100, 100, 1920, 1080, scale=1.0)
    assert ok_in is True and err_in is None
    ok_out, err_out = validate_pixel_target(1920, 100, 1920, 1080, scale=1.0)
    assert ok_out is False and "out of bounds" in (err_out or "").lower()


def test_plan_zoom_crop_and_remap() -> None:
    target = NormBox(495.0, 495.0, 505.0, 505.0)
    plan = plan_zoom_crop(target, (1920, 1080), pad_ratio=0.25, min_crop=160)
    cx1, cy1, cx2, cy2 = plan.crop_box_px
    assert (cx2 - cx1) >= 160
    assert (cy2 - cy1) >= 160

    # Center of crop maps back to center of full frame
    remapped = plan.remap_crop_point((cx2 - cx1) / 2.0, (cy2 - cy1) / 2.0)
    assert abs(remapped.x - 500.0) < 2.0
    assert abs(remapped.y - 500.0) < 2.0

    remapped_norm = plan.remap_crop_norm_point(NormPoint(500.0, 500.0))
    assert abs(remapped_norm.x - 500.0) < 2.0
    assert abs(remapped_norm.y - 500.0) < 2.0


def test_a11y_first_resolution_degradation_and_confirmation_gate() -> None:
    # A11y candidate beats vision candidate even with lower confidence
    a11y_cand = {"name": "Save", "role": "push button", "norm_box": (100, 100, 180, 140), "confidence": 0.8}
    vis_cand = {"name": "Save", "role": "button", "norm_box": (102, 102, 178, 138), "confidence": 0.99}
    resolved = resolve_grounded_target(
        "Save",
        a11y_candidates=[a11y_cand],
        vision_candidates=[vis_cand],
    )
    assert isinstance(resolved, GroundTarget)
    assert resolved.source == "a11y"
    assert resolved.requires_confirmation is False

    # Unavailable AT-SPI reader degrades cleanly to crop_vision + refiner
    def broken_a11y(_q: str):
        raise RuntimeError("AT-SPI D-Bus unavailable")

    grounder = DesktopGrounder(a11y_reader=broken_a11y)
    refined = grounder.resolve(
        "Delete File",
        vision_candidates=[{"name": "Delete File", "role": "button", "norm_box": (300, 300, 340, 330)}],
        frame_size=(1920, 1080),
        crop_refiner=lambda plan: plan.remap_crop_norm_point(NormPoint(500.0, 500.0)),
    )
    assert refined is not None
    assert refined.source == "crop_vision"
    assert refined.requires_confirmation is True


def test_verify_transition_detects_noop_and_bounded_retries() -> None:
    s0 = {"focused_widget": "btn_save", "window_title": "Editor", "modal_open": False, "dom_hash": "abc"}
    # No-op click -> verified=False, changed=False, should_retry=True until max_retries
    res_noop = verify_transition(s0, dict(s0), expected_kind="any", attempt=0, max_retries=2)
    assert res_noop.verified is False
    assert res_noop.changed is False
    assert res_noop.should_retry is True

    res_exhausted = verify_transition(s0, dict(s0), expected_kind="any", attempt=2, max_retries=2)
    assert res_exhausted.should_retry is False

    # Modal opened -> verified=True
    s_modal = dict(s0, modal_open=True)
    res_modal = verify_transition(s0, s_modal, expected_kind="modal")
    assert res_modal.verified is True
    assert res_modal.changed is True
